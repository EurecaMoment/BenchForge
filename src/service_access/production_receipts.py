"""Batch and cache canonical scene receipts for one production operation."""
from functools import cached_property
from itertools import chain
from pathlib import Path

from service_access.scene_service import service_call


_CORPUS_FIELDS = frozenset({
    'split', 'partition', 'partition_isolation', 'preserve_source_splits', 'split_policy',
    'requested_split', 'source_split', 'split_counts', 'per_partition', 'per_template_partitions',
    'sft_split', 'partitions', 'splits', 'scene_partition', 'scene_split', 'inherited_split',
    'partition_conflicts', 'partition_counts', 'preserve_splits',
})
_SOURCE_FIELDS = frozenset({
    'scene_selection', 'scene_sources', 'sources', 'selected', 'scene_design',
    'scenes', 'designs', 'provenance', 's3_provenance', 'selected_scenes', 'dataset',
    'scene_brief', 'scene_source_receipt', 'retained_frames', 'native_episodes', 'frames',
    'selections', 'source_scenes', 'used_scene_sources', 'scene_receipts',
})


def production_fields(value):
    """Remove corpus labels from source metadata without changing user-defined answers or parameters."""
    if isinstance(value, list):
        return [production_fields(entry) for entry in value]
    if not isinstance(value, dict):
        return value
    return {key: production_fields(field) if key in _SOURCE_FIELDS else field
            for key, field in value.items() if key not in _CORPUS_FIELDS}


def retained_references(source):
    """Normalize capture_views result fields and the existing S3 provenance spelling."""
    if 'retained_frames' in source:
        references = source['retained_frames']
        if not isinstance(references, list):
            raise ValueError('Retained frame references must align with the media list')
    elif any(key in source for key in ('capture_batch', 'frame_source_archive', 'batch_id')):
        references = [source]
    else:
        return []
    result = []
    for ref in references:
        if ref is None:
            result.append(None)
            continue
        if not isinstance(ref, dict):
            raise ValueError('Retained frame reference must contain its batch, job and view IDs')
        claim = {}
        for key, alias in [('batch_id', 'capture_batch'), ('job_id', 'capture_job_id'), ('view_id', 'frame_id')]:
            if key in ref and alias in ref and ref[key] != ref[alias]:
                raise ValueError('Conflicting retained frame identity: ' + key)
            claim[key] = ref.get(key, ref.get(alias))
        result.append(claim)
    return result


def _resolve_artifact_paths(receipt):
    return frozenset(Path(name).resolve() for name in receipt.get('artifacts', ()))


class _VerifiedSceneReceipt(dict):
    @cached_property
    def inventory(self):
        return frozenset(map(Path, self.get('artifacts', ())))

    @cached_property
    def artifact_paths(self):
        # Each fresh service response gets its own immutable authorization index.
        return _resolve_artifact_paths(self)


def inventory_paths(receipt):
    """Match listed names using local path syntax, without following links or consulting disk."""
    if isinstance(receipt, _VerifiedSceneReceipt):
        return receipt.inventory
    return frozenset(map(Path, receipt.get('artifacts', ())))


def approved_artifact_paths(receipt):
    """Reuse canonical paths only for an operation's verified service receipt."""
    if isinstance(receipt, _VerifiedSceneReceipt):
        return receipt.artifact_paths
    return _resolve_artifact_paths(receipt)


class SceneReceipts:
    # Bind service configuration and invocation entry points, initializing the production acceptance receipt cache for this batch.
    def __init__(self, config_path, call=service_call):
        self.config_path = config_path
        self.call = call
        self.receipts = {}
        self._claims = {}

    # Batch retrieve genuine production acceptance receipts by task and revision, verify sources, and reuse cached results.
    def require(self, sources):
        if not self.config_path:
            raise ValueError('Production acceptance requires the configured BenchForge service')
        requested = {}
        inventory = set()
        for source in sources:
            task_id, revision = source.get('task_id'), source.get('revision')
            if not task_id or type(revision) is not int:
                raise ValueError('Evidence provenance must include the captured task_id and revision')
            key = (task_id, revision)
            if source.get('discover_camera_recordings') is True:
                inventory.add((task_id, revision))
            frames, episodes = requested.setdefault(key, ({}, {}))
            episode_ids = source.get('native_episode_ids', [])
            if not isinstance(episode_ids, list) or any(not isinstance(item, str) or not item for item in episode_ids):
                raise ValueError('Native episode references must be a list of IDs')
            for episode in chain(episode_ids, (source.get('native_episode_id'),)):
                if isinstance(episode, str) and episode:
                    episodes[episode] = None
            for ref in retained_references(source):
                if ref and all(isinstance(v, str) and v for v in ref.values()):
                    frames[(ref['batch_id'], ref['job_id'], ref['view_id'])] = ref
        pending, updated_claims = {}, {}
        for key, (frames, episodes) in requested.items():
            known_frames, known_episodes, discovered = self._claims.get(key, ({}, {}, False))
            discover = discovered or key in inventory
            if (key in self.receipts and discover == discovered
                    and frames.keys() <= known_frames.keys() and episodes.keys() <= known_episodes.keys()):
                continue
            combined_frames = {**known_frames, **frames}
            combined_episodes = {**known_episodes, **episodes}
            # An expanded claim replaces the cached receipt. Preserve discovery
            # when adding frames so the service returns all requested evidence.
            updated_claims[key] = (combined_frames, combined_episodes, discover)
            pending[key] = {'task_id': key[0], 'revision': key[1]}
            if discover:
                pending[key]['discover_camera_recordings'] = True
            if combined_frames:
                pending[key]['retained_frames'] = list(combined_frames.values())
            if combined_episodes:
                pending[key]['native_episode_ids'] = list(combined_episodes)
        if pending:
            result = self.call('/production/acceptance', {'scene_sources': list(pending.values())}, self.config_path)
            returned = {}
            for row in result.get('scenes', []):
                if row.get('state') != 'accepted' or row.get('authority') != 'production-service-task-record':
                    raise ValueError('Production service did not verify this scene')
                key = (row['task_id'], row['revision'])
                if key not in pending or key in returned:
                    raise ValueError('Production service returned an unrequested scene')
                if 'retained_frames' in pending[key]:
                    row = {**row, '_requested_frames': pending[key]['retained_frames']}
                if 'native_episode_ids' in pending[key]:
                    row = {**row, '_requested_episodes': pending[key]['native_episode_ids']}
                returned[key] = _VerifiedSceneReceipt(production_fields(row))
            if pending.keys() != returned.keys():
                raise ValueError('Production service omitted a required scene acceptance')
            self.receipts.update(returned)
            self._claims.update(updated_claims)
        return [self.receipts[(row['task_id'], row['revision'])] for row in sources]

    # Extract task identity from the source field of data records to obtain the corresponding production acceptance receipt.
    def for_record(self, record):
        return self.require([record.get('provenance') or {}])[0]
