"""Scene submission and retry decisions; persistence owns transactions and fences."""

import json
from pathlib import Path
from storage.files import safe_path, write_json
from service_access.runtime_config import environment_value
from capabilities.scene_authoring.program_submission import submission_identity
from capabilities.scene_authoring.validation.acceptance import (
    MISSING_TRELLIS_REVIEW, SCENE_ACCEPTANCE_POLICY_VERSION, admit_program, native_capture,
    require_accepted, verify_capture_versions,
)
from capabilities.scene_authoring.validation.policy import policy_for, check_references
from capabilities.scene_authoring.validation.visual_fidelity import incomplete_only
from capabilities.isaac_sim.grpc.receipts import retained_observation_timeout
from capabilities.isaac_sim.scene_requirements import validate_scene_requirements
from pipelines.scene_production.service_failures import (
    failure_issues, is_execution_diagnosis, is_service_failure, verify_capture_service_recovery,
)


def missing_imported_session(remote, directory, generation):
    """A missing retained state after a successful import needs a fresh session."""
    error = remote.get('failure') or {}
    if (remote.get('operation') != 'extension.physics.step' or
            error.get('code') != 'FAILED_PRECONDITION'):
        return False
    jobs = directory / 'isaac_sim' / f'attempt_{generation}' / 'jobs'
    try:
        imported = json.loads((jobs / 'import/receipt.json').read_bytes())
        request = json.loads((jobs / 'settle/request.json').read_bytes())
        session = imported['result']['session_id']
        expected = request['payload']['extension']['arguments']['session_id']
    except (KeyError, TypeError, OSError, ValueError):
        return False
    message = str(error.get('message', ''))
    return (imported['state'] == 'SUCCEEDED' and session and session == expected
            and request.get('request_id') == remote.get('request_id')
            and 'No such file or directory' in message
            and f'/sessions/{session}/session.json' in message)


def planning_storage_failure(task):
    """A full disk during handoff leaves the frozen submission and capture budget intact."""
    failure = task.get('failure') or {}
    unit = task['unit']
    return (unit.get('phase') == 'plan' and bool(unit.get('submitted_program'))
            and failure.get('error') == 'OSError'
            and str(failure.get('detail', '')).startswith('[Errno 28] No space left on device'))


def retryable_review_failure(failure):
    """Recognize transport failures and restored model credentials in stored review failures."""
    kind = failure.get('error')
    if kind in {'SceneReviewConfigurationError', 'ModelOutputLimitError'}:
        return True
    if kind == 'HTTPError':
        return str(failure.get('detail', '')).startswith(tuple(
            f'HTTP Error {code}:' for code in (408, 429, 500, 502, 503, 504)
        ))
    if kind == 'ValueError':
        if str(failure.get('detail', '')).startswith(
                'model response incomplete: done=True, finish_reason=max_output_tokens,'):
            return True
        name = environment_value('BENCHFORGE_MODEL_API_KEY_ENV')
        return bool(name and failure.get('detail') == f'The scene model token_env references unset variable {name}'
                    and environment_value(name))
    return kind in {'TimeoutError', 'URLError', 'ConnectionError', 'OSError', 'RemoteDisconnected',
                    'ConnectionResetError', 'ConnectionAbortedError'}


def frozen_review_capture(directory, unit):
    paths = ['program.json', 'capture/report.json', 'capture/evidence.json']
    program, report, evidence = (json.loads(safe_path(directory, name, must_exist=True).read_bytes())
                                 for name in paths)
    token = unit.get('capture_token')
    frame_ids = {row.get('frame_id') for row in evidence.get('frames', [])}
    views = {f'view_{index}' for index, _ in enumerate(program.get('cameras', []))}
    if (not token or token != report.get('token') or token != evidence.get('token')
            or report.get('status') != 'captured' or report.get('renderable') is not True
            or evidence.get('origin') not in {'isaac_native', 'isaacsim_rpc'}
            or not views or not views <= frame_ids):
        raise ValueError('Review-only recovery requires a completed native capture for every planned camera')
    if evidence['origin'] == 'isaacsim_rpc':
        paths.append('capture/manifest.json')
    paths.extend(f'capture/{name}.png' for name in sorted(views))
    versions = {}
    for name in paths:
        stat = safe_path(directory, name, must_exist=True).stat()
        versions[name] = [stat.st_size, stat.st_mtime_ns]
    return versions


def review_retry_evidence(directory, unit, *, archived):
    """Bind a re-review to the same admitted native capture and every planned view."""
    relative = (f'previous_scene_review/before_policy_{SCENE_ACCEPTANCE_POLICY_VERSION}/scene_acceptance.json'
                if archived else 'scene_acceptance.json')
    receipt_path = safe_path(directory, relative)
    if not receipt_path.is_file():
        raise ValueError('Review-only retry requires a saved failed scene acceptance')
    receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
    versions = receipt.get('evidence_versions')
    verify_capture_versions(directory, versions)
    report = json.loads((directory / 'capture/report.json').read_text(encoding='utf-8'))
    evidence = json.loads((directory / 'capture/evidence.json').read_text(encoding='utf-8'))
    program = json.loads((directory / 'program.json').read_text(encoding='utf-8'))
    token = unit.get('capture_token')
    camera_count = len(program.get('cameras', []))
    frame_ids = {row.get('frame_id') for row in evidence.get('frames', []) if isinstance(row, dict)}
    if (not token or any(row.get(key) != token for row, key in (
            (receipt, 'capture_token'), (report, 'token'), (evidence, 'token')))
            or report.get('status') != 'captured' or report.get('renderable') is not True
            or not native_capture(report, evidence, directory / 'capture') or not camera_count
            or any(f'capture/view_{index}.png' not in versions or f'view_{index}' not in frame_ids
                   for index in range(camera_count))):
        raise ValueError('Review-only retry needs the original native capture token and all frozen camera views')
    return receipt


class SceneLifecycle:
    # Bind the scene workspace for policy resolution and lifecycle operations.
    def __init__(self, root, *, capture_settings=None):
        self.root = Path(root)
        self.capture_settings = capture_settings

    # Extract stable identities for submitted programs and their receipts for idempotent task comparison.
    def auxiliary_cleanup_only(self, previous, current):
        from capabilities.scene_authoring.validation.program import is_auxiliary_scene_object

        removed = {obj['id'] for obj in previous['objects'] if is_auxiliary_scene_object(obj)}
        if not removed or not current['objects']:
            return False
        expected = {**previous, 'objects': [obj for obj in previous['objects'] if obj['id'] not in removed]}
        if len(previous['cameras']) != len(current['cameras']):
            return False
        real_ids = {obj['id'] for obj in expected['objects']}
        expected['cameras'] = []
        for camera, revised in zip(previous['cameras'], current['cameras']):
            clean = dict(camera)
            if 'required_object_ids' in clean:
                old_targets = set(clean['required_object_ids'])
                new_targets = set(revised.get('required_object_ids', []))
                if not (old_targets - removed <= new_targets <= real_ids):
                    return False
                if len(new_targets - old_targets) > len(old_targets & removed):
                    return False
                clean['required_object_ids'] = revised['required_object_ids']
            expected['cameras'].append(clean)
        return current == expected

    def submission_identity(self, submission):
        return submission_identity(submission)

    # Validate references and explicit program requirements by workflow and execution mode to determine scenario task admission.
    def admit(self, intents, workflow, submitted_programs):
        frozen_design = None
        scene_modes = (
            [intent.get("execution_mode") for intent in intents] if workflow == "scene" else []
        )
        policies = {mode: policy_for(self.root, mode) for mode in set(scene_modes)}
        policy = next((value for value in policies.values() if value), {})
        if policy:
            check_references(intents, policy)
            requires_scene_programs = workflow == "scene" and any(
                mode in (None, "production") for mode in scene_modes
            )
            if requires_scene_programs:
                if (
                    not submitted_programs
                    or len(submitted_programs) != len(intents)
                    or any(not row for row in submitted_programs)
                ):
                    raise ValueError(
                        "Realistic production requires complete SceneProgram snapshots; no planner fallback"
                    )
                for intent, submission in zip(intents, submitted_programs):
                    mode = intent.get("execution_mode")
                    admission = admit_program(
                        self.root, submission["program"], allow_generated=True, execution_mode=mode,
                        reviewed_mesh_bindings=submission.get('reviewed_mesh_bindings'),
                    )
                    if len(intents) == 1:
                        declaration = admission.get('scene_brief') or admission.get('geometry_exception') or {}
                        frozen_design = {k: declaration[k] for k in ('id','scene_design_id','plan_path','plan_version') if k in declaration}
                    lineage_task_id = intent.get("refine_task_id") or intent.get("extend_task_id")
                    if lineage_task_id:
                        from capabilities.scene_authoring.contracts.scene_design import (
                            require_prior_brief,
                        )

                        require_prior_brief(
                            admission.get("scene_brief") or {},
                            self.root
                            / lineage_task_id
                            / (
                                "revision_"
                                + str(intent.get("refine_revision", intent.get("extend_revision")))
                            ),
                        )
        for submission in submitted_programs or []:
            if submission:
                validate_scene_requirements(submission["program"])
        return frozen_design

    # Require valid production acceptance receipt before scene workflow completion.
    def require_success(self, directory, unit):
        if unit.get("workflow", "scene") == "scene":
            require_accepted(self.root, directory, unit.get("intent", {}).get("execution_mode"))

    def review_only_requested(self, unit):
        return (unit.get('scene_review_policy_version') == SCENE_ACCEPTANCE_POLICY_VERSION
                or bool(unit.get('review_transport_capture_versions')))

    def review_only(self, task, *, engine=None):
        unit = task['unit']
        mode = unit['intent'].get('execution_mode')
        if unit.get('workflow', 'scene') != 'scene' or unit['phase'] != 'review' or not policy_for(self.root, mode):
            raise ValueError('Review-only retry requires a production scene in the review phase')
        from capabilities.scene_authoring.contracts.scene_design import capture_retry_directory

        directory = capture_retry_directory(self.root, task['id'], unit['revision'])
        failure = task.get('failure') or {}
        if failure.get('stage', 'review') == 'review' and retryable_review_failure(failure):
            resumes = unit.get('review_transport_resumes', int(bool(unit.get('review_transport_capture_versions'))))
            if resumes >= 2:
                raise ValueError('Retained review retried twice without a verdict. Confirm the review model stream before retrying.')
            versions = unit.get('review_transport_capture_versions') or frozen_review_capture(directory, unit)
            verify_capture_versions(directory, versions)
            admit_program(self.root, json.loads((directory / 'program.json').read_bytes()), execution_mode=mode)
            return {**unit, 'review_transport_capture_versions': versions, 'review_transport_resumes': resumes + 1}
        receipt = review_retry_evidence(directory, unit, archived=False)
        if (receipt.get('enforced') is True and receipt.get('passed') is False
                and (incomplete_only(receipt.get('issues', []))
                     or receipt.get('review_schema_retryable') is True
                     and bool(receipt.get('review_schema_issues'))
                     and set(receipt['issues']) <= set(receipt['review_schema_issues']))):
            resumes = unit.get('review_transport_resumes', 0)
            if resumes >= 2:
                raise ValueError('Retained review still has incomplete or conflicting review evidence after two retries')
            return {**unit, 'review_transport_capture_versions': receipt['evidence_versions'],
                    'review_transport_resumes': resumes + 1}
        old_policy = receipt.get('policy_version', 1)
        older_policy = type(old_policy) is int and old_policy < SCENE_ACCEPTANCE_POLICY_VERSION
        incomplete_review = (old_policy == SCENE_ACCEPTANCE_POLICY_VERSION
                             and receipt.get('issues') == [MISSING_TRELLIS_REVIEW])
        amendment = None
        if engine is not None and receipt.get('enforced') is True and receipt.get('passed') is False:
            from pipelines.scene_production.review_amendment import resolve_support_amendment

            amendment = resolve_support_amendment(engine, task, directory, receipt)
        if (receipt.get('enforced') is not True or receipt.get('passed') is not False
                or not (older_policy or incomplete_review or amendment)):
            raise ValueError('Review-only retry requires a failed acceptance under an older scene policy '
                             'a missing TRELLIS assessment, or an authorized support-target correction')
        admit_program(self.root, json.loads((directory / 'program.json').read_text(encoding='utf-8')),
                      execution_mode=mode, prior_scene_directory=directory,
                      review_brief=amendment['brief'] if amendment else None)
        return {**unit, 'scene_review_policy_version': SCENE_ACCEPTANCE_POLICY_VERSION,
                **({'review_amendment': amendment} if amendment else {})}

    # Construct the next attempt based on failed stages, operation feedback, and recovery modes, preserving existing successful artifacts.
    def interrupted_layout(self, task):
        if task['state'] != 'SUCCEEDED' or task['unit'].get('workflow') != 'layout':
            return False
        from capabilities.asset_generation.reference_layout_stage import interrupted_reconstruction
        from capabilities.scene_authoring.validation.incremental import read_record
        path = self.root / task['id'] / f"revision_{task['unit']['revision']}" / 'layout_estimate.json'
        return interrupted_reconstruction(read_record(path))

    def validate_retry(self, task, feedback, directory_for):
        """Validate frozen scene and service inputs without holding a database transaction."""
        tid = task["id"]
        recovery_id = None
        settings_changed = False
        failure = task.get('failure') or {}
        compile_issue = next((issue for issue in failure_issues(failure)
                              if issue.get('code') == 'scene_compile_inputs_invalid'), None)
        if compile_issue and feedback is None:
            from capabilities.isaac_sim.compile_worker import compiler_failure
            unit = task['unit']
            attempt = directory_for(tid, unit['revision']) / 'isaac_sim' / f"attempt_{unit.get('capture_generation', 0)}"
            if (attempt / 'compile-failure.json').is_file() and compiler_failure(attempt):
                from service_access.configuration import capture_request_settings, isaac_unified_settings

                frozen = json.loads((attempt / 'capture.json').read_bytes())
                if self.capture_settings is not None and not any((attempt / 'jobs').glob('*/request.json')):
                    current = capture_request_settings(self.capture_settings)
                    current.pop('interactive_preview', None)
                    if frozen['protocol'] == 'a100sim.v1.Simulator':
                        current.pop('unified_capture', None)
                    else:
                        current = isaac_unified_settings(current)
                    settings_changed = capture_request_settings(frozen['settings']) != current
                if not settings_changed:
                    raise ValueError('The frozen inputs and compiler still match the failed compilation. '
                                     'Refine the scene or deploy the corrected compiler before retrying: '
                                     + compile_issue['message'])
        if feedback is None and planning_storage_failure(task):
            import shutil
            if shutil.disk_usage(self.root).free == 0:
                raise ValueError('Free space on the production volume before retrying this task')
            return False, None
        remote = failure.get('remote_job_failure') or {}
        export_probe = (remote.get('operation') in ('scene.export', 'extension.scene.export')
                        and bool(remote.get('job_id')))
        capture_observer_detached = (
            remote.get('operation') == 'extension.scene.capture'
            and failure.get('native_receipts_retained') is True
            and retained_observation_timeout(remote)
        )
        missing_session = (remote.get('operation') == 'extension.physics.step'
                           and missing_imported_session(remote, directory_for(tid, task['unit']['revision']),
                                                        task['unit'].get('capture_generation', 0)))
        if is_execution_diagnosis(failure) and not (export_probe or capture_observer_detached or missing_session):
            raise ValueError(
                'Inspect the retained Isaac Sim failure and correct the asset or execution path '
                'before retrying; unchanged capture is blocked'
            )
        service_recovery = export_probe or is_service_failure(failure)
        if service_recovery:
            if task['unit']['phase'] != 'capture' or feedback is not None:
                raise ValueError('Resolve the service contract and recheck the saved capture; scene repair feedback cannot fix this failure')
            settings_changed = verify_capture_service_recovery(
                task, directory_for(tid, task['unit']['revision']), capture_settings=self.capture_settings)
        if policy_for(self.root) and task["unit"].get("workflow", "scene") == "scene":
            from capabilities.scene_authoring.contracts.scene_design import capture_retry_directory
            from capabilities.scene_authoring.contracts.scene_design import review_retry_directory

            mode = task["unit"].get("intent", {}).get("execution_mode")
            capture_failure = (
                task["unit"]["phase"] == "capture"
                and (task.get("failure") or {}).get("stage")
                in {"capture_transport", "capture_execution", "capture_service_contract"}
                and feedback is None
            )
            review_failure = (
                task["unit"]["phase"] == "review"
                and feedback is None
                and retryable_review_failure(failure)
            )
            if not capture_failure and not review_failure:
                raise ValueError(
                    "Only review transport or capture execution/transport failures can retry; repair scene quality through capture/refine"
                )
            directory = (
                capture_retry_directory(self.root, tid, task["unit"]["revision"])
                if capture_failure
                else review_retry_directory(self.root, tid)
            )
            admit_program(
                self.root, json.loads((directory / "program.json").read_text()), execution_mode=mode
            )
            if review_failure and task["unit"].get("review_transport_retries", 0) >= 2:
                import time
                from pipelines.scene_production.service_failures import ServiceRecoveryPending

                retries = task["unit"]["review_transport_retries"]
                if retries >= 5:
                    raise ValueError("Repeated model transport failures. Check provider health before retrying.")
                updated = task.get('updated_at') or task.get('ready_at') or 0
                if hasattr(updated, 'timestamp'):
                    updated = updated.timestamp()
                remaining = 45 * (retries - 1) - (time.time() - updated)
                if remaining > 0:
                    raise ServiceRecoveryPending(
                        f"Model transport retry available in {int(remaining) + 1}s",
                        code='MODEL_TRANSPORT_RECOVERY_PENDING')
        return settings_changed, recovery_id

    def retry(self, task, feedback, capture_mode, directory_for, *, validation=None):
        if capture_mode == 'review_only':
            if feedback is not None:
                raise ValueError('Review-only retry uses frozen evidence and accepts no repair feedback')
            return self.review_only(task)
        settings_changed, recovery_id = validation if validation is not None else self.validate_retry(
            task, feedback, directory_for)
        tid = task['id']
        unit = dict(task["unit"])
        phase = unit["phase"]
        old = directory_for(tid, unit["revision"])
        if capture_mode != "auto" and not (
            phase == "capture"
            and (task.get("failure") or {}).get("stage")
            in {"capture_transport", "capture_execution", "capture_service_contract"}
        ):
            raise ValueError("capture_mode applies only to capture execution/transport failures")
        if recovery_id:
            unit.update(
                review_transport_recovery_id=recovery_id,
                previous_review_transport_retries=unit.get("review_transport_retries", 0),
                review_transport_retries=0,
            )
        if policy_for(self.root) and phase == "review":
            unit["review_transport_retries"] = unit.get("review_transport_retries", 0) + 1
        if phase == "capture" and (task.get("failure") or {}).get("stage") in {
            "capture_transport",
            "capture_execution",
            "capture_service_contract",
        }:
            from capabilities.isaac_sim.recovery import prepare_retry

            remote_failure = (task.get('failure') or {}).get('remote_job_failure') or {}
            recover_export = (capture_mode == 'resume' and not settings_changed
                              and remote_failure.get('operation') in ('scene.export', 'extension.scene.export'))
            unit = prepare_retry(
                directory_for(tid, unit["revision"]),
                unit,
                'restart' if settings_changed else capture_mode,
                recover_export=recover_export,
                retired_protocol=(task.get("failure") or {}).get("code")
                == "CAPTURE_PROTOCOL_MIGRATED",
            )
        if feedback is not None:
            if phase != "plan":
                raise ValueError(
                    "retry feedback requires a failed planning stage; use refine for captured scenes"
                )
            unit["operator_feedback"] = feedback
        if phase == "plan" and not planning_storage_failure(task):
            # Failed structural proposals and model traces remain immutable.
            # A repaired planner must not replay cached invalid responses.
            if unit.get("quality_repairs"):
                unit.setdefault("quality_source_revision", unit["revision"] - 1)
            if (old / "repair_seed.json").exists():
                import shutil

                shutil.copy2(
                    old / "repair_seed.json",
                    directory_for(tid, unit["revision"] + 1) / "repair_seed.json",
                )
            else:
                seeds = sorted(
                    old.glob("model_calls/scene_plan_*/validation_error.json"),
                    key=lambda p: int(p.parent.name.rsplit("_", 1)[-1]),
                    reverse=True,
                )
                for seed_path in seeds:
                    seed = json.loads(seed_path.read_text())
                    if isinstance(seed.get("proposal"), dict):
                        write_json(
                            directory_for(tid, unit["revision"] + 1) / "repair_seed.json", seed
                        )
                        break
            unit.update(revision=unit["revision"] + 1, engineering_retry=True)
        if phase == "review" and (old / "capture" / "report.json").exists():
            report = json.loads((old / "capture" / "report.json").read_text())
            if report["status"] != "captured":
                unit.update(revision=unit["revision"] + 1, phase="capture", engineering_retry=True)
                import shutil

                shutil.copy2(
                    old / "program.json", directory_for(tid, unit["revision"]) / "program.json"
                )
                unit.pop("capture_token", None)
        return unit
