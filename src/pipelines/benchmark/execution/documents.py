"""Pipeline authority lives in PostgreSQL; task files are readable projections."""

import logging
import re
from copy import deepcopy
from pathlib import Path
from uuid import uuid4
from database.engine import engine_for
from service_access.access_scope import current_access
from storage.access_documents import (
    DOCUMENT_LIMIT, STEP_RECEIPTS, document_summary, prepare_document, read_document,
    run_document_key, write_document,
)
from storage.artifacts import read, write
from storage.file_versions import file_version
from storage.operation_outputs import logical_value, physical_value, trusted_output_path


_LOG = logging.getLogger(__name__)


class RunDocuments:
    # Bind run root, current access scope, and stable document keys; initialize optimistic concurrency version cache.
    def __init__(self, root, *, project=True):
        self.root = Path(root).resolve()
        self.project = project
        self.access = current_access()
        self.engine = engine_for() if self.access else None
        self.key = run_document_key(self.root)
        self.revisions = {}
        self.pending_projections = {}
        self.step_receipts = {}
        self.decision_plan = None

    def _compact_state(self, document):
        """Persist each changed immutable receipt once; state carries bounded summaries."""
        cache = self.__dict__.setdefault('step_receipts', {})
        references = {}
        for step, value in document.get('steps', {}).items():
            prior = cache.get(step)
            if prior is None or prior[1] != value:
                name = '.step-receipts/' + uuid4().hex + '.json'
                self.save(name, value)
                prior = (name, deepcopy(value))
                cache[step] = prior
            references[step] = prior[0]
        return self._state_projection(document, references)

    @staticmethod
    def _state_projection(document, references):
        summaries = document_summary('state.json', document)['steps']
        return {**document, 'steps': summaries, STEP_RECEIPTS: references}

    def _project(self, name, document, revision):
        """The authority revision remains pending until its atomic file write succeeds."""
        if not getattr(self, 'project', True):
            return True
        destination = self.root / name
        stamp = self.root / '.projection-revisions' / (name + '.json')
        try:
            private = trusted_output_path(destination)
            if private:
                try:
                    previous = read(stamp)
                    if previous == {'revision': revision, 'file_version': file_version(destination)}:
                        self.__dict__.setdefault('pending_projections', {}).pop(name, None)
                        return True
                except (OSError, ValueError, UnicodeError):
                    pass
            write(destination, document)
            if private:
                write(stamp, {'revision': revision, 'file_version': file_version(destination)})
        except OSError as error:
            self.__dict__.setdefault('pending_projections', {})[name] = revision
            _LOG.warning('Pipeline projection pending: run=%s document=%s revision=%s error_type=%s',
                         self.key, name, revision, type(error).__name__, exc_info=True)
            return False
        self.__dict__.setdefault('pending_projections', {}).pop(name, None)
        return True

    def repair_projections(self, names=None):
        """Reload the latest committed revision before retrying a projection."""
        if self.access is None:
            return
        for name in list(self.pending_projections if names is None else names):
            self.load(name)

    # Restore run documents from a trusted database or local file, recording versions and restoring the current private execution path.
    def load(self, name, default=None):
        if self.access is None:
            file = self.root / name
            if not file.is_file():
                return default
            document = read(file)
            if name == 'state.json' and STEP_RECEIPTS in document:
                references = document[STEP_RECEIPTS]
                if (not isinstance(references, dict) or any(not isinstance(value, str)
                        or not re.fullmatch(r'\.step-receipts/[0-9a-f]{32}\.json', value)
                        for value in references.values())):
                    raise ValueError('Pipeline step receipt references are invalid')
                steps = {}
                for step, reference in references.items():
                    path = self.root / reference
                    if (not path.is_file() or path.is_symlink() or path.parent.is_symlink()
                            or not path.resolve().is_relative_to(self.root)):
                        raise ValueError(f'Pipeline committed step receipt is missing: {step}')
                    steps[step] = read(path)
                    self.step_receipts[step] = (reference, deepcopy(steps[step]))
                document = {key: value for key, value in document.items() if key != STEP_RECEIPTS}
                document['steps'] = steps
            return document
        row = read_document(self.engine, self.access.scope, self.key, name)
        self.revisions[name] = row['revision'] if row else 0
        if not row:
            return default
        document = physical_value(row['document'])
        projection = document
        if name == 'state.json' and 'step_references' in row:
            self.step_receipts = {step: (reference, deepcopy(document['steps'][step]))
                                  for step, reference in row['step_references'].items()}
            for step, reference in row['step_references'].items():
                self._project(reference, document['steps'][step], 1)
            projection = self._state_projection(document, row['step_references'])
        # Every authority load repairs its projection, including a process exit
        # immediately after commit that could not leave a local pending marker.
        self._project(name, projection, row['revision'])
        return document

    # Save database documents after comparing against the read version, while also writing file copies to the run directory.
    def save(self, name, document):
        event = None
        if name == 'state.json' and getattr(self, 'decision_plan', None):
            from pipelines.benchmark.execution.decision_state import transition

            event = transition(self.decision_plan, document, documents=self)
        if self.access is not None:
            if name not in self.revisions:
                self.load(name)
            projection = self._compact_state(document) if name == 'state.json' and document.get('steps') else document
            value = logical_value(projection)
            encoded = prepare_document(value)
            options = {'prepared': encoded, 'split_large': encoded.size > DOCUMENT_LIMIT}
            if event:
                options['transition'] = logical_value(event)
            row = write_document(self.engine, self.access.scope, self.key, name, value,
                                 expected_revision=self.revisions[name], **options)
            self.revisions[name] = row['revision']
            self._project(name, projection, row['revision'])
        else:
            if event:
                path = f".transitions/{document['state_rev']:08d}-{uuid4().hex}.json"
                write(self.root / path, {**event, 'previous': document.get('transition_ref')})
                document['transition_ref'] = path
            projection = self._compact_state(document) if name == 'state.json' and document.get('steps') else document
            write(self.root / name, projection)
