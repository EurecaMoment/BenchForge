"""Small, explicit artifact lineage for composable benchmark pipelines.

The graph records what a pipeline step produced and why it is releasable. It
uses human-readable versions and manifests; it deliberately does not hash
large inputs or scan unrelated files.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from storage.json_io import write_jsonl


_LOG = logging.getLogger(__name__)


STATUSES = {"draft", "candidate", "verified", "rejected", "superseded"}


# Return the UTC ISO timestamp used for artifact recording.
def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# Recursively traverse dictionaries and lists to yield all descendant values with keys.
def _walk(value: Any):
    if isinstance(value, dict):
        for key, child in value.items():
            yield str(key), child
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


# Extract and deduplicate source paths declared in parameters without reading or inferring file contents.
def evidence_refs(arguments: dict[str, Any]) -> list[str]:
    """Return declared source paths without inspecting their contents."""
    keys = {
        "evidence", "input", "source", "dataset", "bundle", "items",
        "predictions", "scene_program_path", "scene_file", "asset_path",
    }
    result = []
    for key, value in _walk(arguments):
        if key not in keys:
            continue
        values = value if isinstance(value, list) else [value]
        for item in values:
            if isinstance(item, str) and item not in result:
                result.append(item)
    return result


# Recursively extract root step names from delayed binding references, preserving first-occurrence order.
def binding_roots(value: Any) -> list[str]:
    roots = []
    if isinstance(value, str) and value.startswith("$"):
        root = value[1:].split(".", 1)[0]
        if root and root not in roots:
            roots.append(root)
    elif isinstance(value, dict):
        for child in value.values():
            for root in binding_roots(child):
                if root not in roots:
                    roots.append(root)
    elif isinstance(value, list):
        for child in value:
            for root in binding_roots(child):
                if root not in roots:
                    roots.append(root)
    return roots


# Prioritize explicit artifact types; otherwise, infer known types based on operation semantics.
def artifact_type(operation: str, declared: str | None = None) -> str:
    if declared:
        return declared
    if operation in ("templates.produce",):
        return "benchmark.dataset"
    if operation in ("data.package",):
        return "benchmark.package"
    if operation == "pipeline":
        return "pipeline.output"
    if operation.startswith("benchforge."):
        return "scene." + operation.removeprefix("benchforge.")
    return "pipeline.output"


# Construct a unified contract check record, marking the pass status and description.
def _check(name: str, passed: bool, message: str) -> dict[str, Any]:
    return {"id": name, "status": "passed" if passed else "failed", "message": message}


# Verify only artifact structure contracts owned by the repository; explicitly mark unknown types as not applicable rather than treating them as proof of authenticity.
def contract_result(kind: str, result: Any) -> dict[str, Any]:
    """Apply only shape-level contracts owned by this repository.

    Content and simulator truth remain task-specific. Unknown artifact types
    are recorded as not_applicable instead of being silently treated as proof.
    """
    checks: list[dict[str, Any]] = []
    if not isinstance(result, dict):
        checks.append(_check("result_object", False, "step result must be a JSON object"))
    elif kind == "benchmark.dataset":
        for name in ("dataset", "report", "accepted"):
            checks.append(_check(name, name in result, f"dataset result contains {name}"))
    elif kind == "benchmark.package":
        for name in ("dataset", "accepted", "quality_report"):
            checks.append(_check(name, name in result, f"package result contains {name}"))
        checks.append(_check("bundle", any(key.endswith("_bundle") for key in result),
                             "package result exposes a public or authority bundle"))
    elif kind == "pipeline.output":
        checks.append(_check("result_object", isinstance(result, dict), "pipeline output is structured"))
    else:
        return {"status": "not_applicable", "checks": [], "errors": [],
                "note": "No generic content contract; use the operation-specific verifier."}
    errors = [item["message"] for item in checks if item["status"] == "failed"]
    return {"status": "failed" if errors else "passed", "checks": checks,
            "errors": errors, "note": "Shape contract only; it does not establish GT or scene quality."}


@dataclass
class ArtifactRecord:
    artifact_id: str
    artifact_type: str
    version: int
    parents: list[str] = field(default_factory=list)
    producer: str = ""
    evidence_refs: list[str] = field(default_factory=list)
    contract_results: dict[str, Any] = field(default_factory=dict)
    status: str = "candidate"
    result_path: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_now)

    # Validate that the artifact status belongs to the allowed set, rejecting invalid ledger records.
    def __post_init__(self):
        if self.status not in STATUSES:
            raise ValueError(f"Unknown artifact status: {self.status}")

    # Convert artifact records into persistable dictionaries with version identifiers.
    def to_dict(self) -> dict[str, Any]:
        return {"schema": "benchforge.artifact/v1", **asdict(self)}


class ArtifactGraph:
    """Append-only lineage manifest for one persisted pipeline run."""

    # Bind the run directory, artifacts, and repair logs, and load existing artifact records.
    def __init__(self, run_root: str | Path, *, committed=None):
        self.root = Path(run_root).resolve()
        self.path = self.root / "artifacts.jsonl"
        self.repair_path = self.root / "repair-plans.jsonl"
        self.root.mkdir(parents=True, exist_ok=True)
        self.records: list[dict[str, Any]] = []
        self.diagnostics = []
        if committed is None:
            from pipelines.benchmark.execution.documents import RunDocuments
            committed = RunDocuments(self.root).load('state.json', {})
        self.committed_ids = set()
        authoritative = {}
        for step_id, step in committed.get('steps', {}).items():
            record = step.get('artifact')
            if isinstance(record, dict) and self._valid(record):
                authoritative[record['artifact_id']] = record
            elif step.get('state') == 'completed':
                self.diagnostics.append({'code': 'missing_committed_artifact', 'step_id': step_id})
        if isinstance(committed.get('artifact'), dict) and self._valid(committed['artifact']):
            record = committed['artifact']
            authoritative[record['artifact_id']] = record
        self.committed_ids.update(authoritative)
        damaged = False
        if self.path.exists():
            with self.path.open('rb') as stream:
                for number, line in enumerate(stream, 1):
                    if not line.strip():
                        continue
                    try:
                        record = json.loads(line)
                        if not self._valid(record):
                            raise ValueError('invalid artifact identity or version')
                    except (UnicodeError, ValueError) as error:
                        damaged = True
                        self.diagnostics.append({'code': 'damaged_artifact_log', 'line': number,
                                                 'error_type': type(error).__name__})
                        continue
                    self.records.append(record)
        by_id = {row['artifact_id']: row for row in self.records}
        changed = damaged
        for identity, record in authoritative.items():
            if by_id.get(identity) != record:
                changed = True
                self.diagnostics.append({'code': 'restored_committed_artifact', 'artifact_id': identity})
                by_id[identity] = record
        self.records = list(by_id.values())
        if changed:
            try:
                if damaged:
                    backup = self.path.with_name('artifacts.damaged.' + uuid4().hex + '.jsonl')
                    # Keep the exact original bytes for diagnosing torn and middle records.
                    with self.path.open('rb') as source, backup.open('xb') as target:
                        import shutil
                        shutil.copyfileobj(source, target)
                    self.diagnostics.append({'code': 'artifact_log_backup', 'path': str(backup)})
                write_jsonl(self.path, self.records)
            except OSError:
                _LOG.exception('Artifact projection repair failed for run %s', self.root)
                self.diagnostics.append({'code': 'artifact_projection_pending'})

    @staticmethod
    def _valid(record):
        return (isinstance(record, dict) and isinstance(record.get('artifact_id'), str)
                and bool(record['artifact_id'].strip()) and type(record.get('version')) is int
                and record['version'] > 0 and isinstance(record.get('metadata', {}), dict)
                and isinstance(record.get('status', 'candidate'), str)
                and record.get('status', 'candidate') in STATUSES)

    # Retrieve the next artifact version number for the same step to preserve history on re-execution.
    def next_version(self, step_id: str) -> int:
        versions = [row.get("version", 0) for row in self.records
                    if row.get("metadata", {}).get("step_id") == step_id]
        return max(versions, default=0) + 1

    # Append artifact records to the JSONL ledger and synchronize the in-memory index.
    def append(self, record: ArtifactRecord) -> dict[str, Any]:
        payload = record.to_dict()
        self.records.append(payload)
        try:
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        except OSError:
            # The committed step owns this record; the JSONL is a repairable projection.
            _LOG.exception('Artifact projection append failed for %s', payload['artifact_id'])
            self.diagnostics.append({'code': 'artifact_projection_pending', 'artifact_id': payload['artifact_id']})
        return payload

    # Append the fix plan to a separate log, preserving previous fix decisions.
    def append_repair(self, plan: dict[str, Any]) -> dict[str, Any]:
        with self.repair_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(plan, ensure_ascii=False) + "\n")
        return plan

    # Filter the ledger by artifact identity; return copies of all records if no identity is specified.
    def find(self, artifact_id: str | None = None) -> list[dict[str, Any]]:
        return [{**row, 'receipt_committed': row['artifact_id'] in self.committed_ids}
                for row in self.records if artifact_id is None or row['artifact_id'] == artifact_id]

    # Summarize artifact counts and status counts, and provide ledger path.
    def summary(self) -> dict[str, Any]:
        counts = {status: 0 for status in sorted(STATUSES)}
        for row in self.records:
            status = row.get("status")
            if status in counts:
                counts[status] += 1
        return {"total": len(self.records), "by_status": counts,
                "path": str(self.path), "committed": len(self.committed_ids),
                "diagnostics": list(self.diagnostics)}


# Determine candidate or rejected status based on structural contracts; operation completion alone does not imply verified quality.
def record_status(result: Any, contract: dict[str, Any]) -> str:
    if contract.get("status") == "failed":
        return "rejected"
    # A completed operation is still only a candidate until its
    # operation-specific quality gate explicitly marks it verified.
    return "candidate"


# Construct versioned artifact records combining operations, parent artifacts, results, and errors, appending them to the ledger.
def make_record(*, graph: ArtifactGraph, run_id: str, step_id: str,
                operation: str, arguments: dict[str, Any], result: Any,
                parent_ids: list[str], declared_type: str | None = None,
                result_path: str | None = None,
                status: str | None = None,
                error: str | None = None, failure_code: str | None = None) -> dict[str, Any]:
    kind = artifact_type(operation, declared_type)
    contract = contract_result(kind, result)
    if error:
        contract = {"status": "failed", "checks": [], "errors": [error],
                    "note": "Step execution failed; result is not release evidence."}
    version = graph.next_version(step_id)
    record = ArtifactRecord(
        artifact_id=f"artifact:{run_id}:{step_id}:v{version}",
        artifact_type=kind,
        version=version,
        parents=list(dict.fromkeys(parent_ids)),
        producer=operation,
        evidence_refs=evidence_refs(arguments),
        contract_results=contract,
        status=status or ("rejected" if error else record_status(result, contract)),
        result_path=result_path,
        metadata={"run_id": run_id, "step_id": step_id,
                  "operation": operation, "error": error,
                  **({"failure_code": failure_code} if failure_code else {})},
    )
    return graph.append(record)


# Read the artifact graph by run, artifact identity, and status, returning records and summaries.
def inspect(args, directory=None, config=None):
    graph = ArtifactGraph(args["run"])
    rows = graph.find(args.get("artifact_id"))
    if args.get("status"):
        rows = [row for row in rows if row.get("status") == args["status"]]
    return {"run": str(graph.root), "artifacts": rows, "summary": graph.summary()}
