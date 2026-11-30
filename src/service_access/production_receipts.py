"""Batch and cache canonical scene receipts for one production operation."""
from service_access.scene_service import service_call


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


class SceneReceipts:
    # 绑定服务配置和调用入口，并为本批次初始化生产验收回执缓存。
    def __init__(self, config_path, call=service_call):
        self.config_path = config_path
        self.call = call
        self.receipts = {}

    # 按任务及修订号批量取得真实生产验收回执，验证来源并复用已缓存结果。
    def require(self, sources):
        if not self.config_path:
            raise ValueError('Production acceptance requires the configured BenchForge service')
        requested = {}
        for source in sources:
            task_id, revision = source.get('task_id'), source.get('revision')
            if not task_id or type(revision) is not int:
                raise ValueError('Evidence provenance must include the captured task_id and revision')
            key = (task_id, revision)
            frames, episodes = requested.setdefault(key, ([], []))
            episode = source.get('native_episode_id')
            if isinstance(episode, str) and episode and episode not in episodes:
                episodes.append(episode)
            for ref in retained_references(source):
                if ref and all(isinstance(v, str) and v for v in ref.values()) and ref not in frames:
                    frames.append(ref)
        pending = {}
        for key, (frames, episodes) in requested.items():
            previous = self.receipts.get(key)
            known = previous.get('_requested_frames', []) if previous else []
            known_episodes = previous.get('_requested_episodes', []) if previous else []
            if (previous is None or any(ref not in known for ref in frames)
                    or any(episode not in known_episodes for episode in episodes)):
                combined = known + [ref for ref in frames if ref not in known]
                combined_episodes = known_episodes + [episode for episode in episodes if episode not in known_episodes]
                pending[key] = {'task_id': key[0], 'revision': key[1]}
                if combined:
                    pending[key]['retained_frames'] = combined
                if combined_episodes:
                    pending[key]['native_episode_ids'] = combined_episodes
        if pending:
            result = self.call('/production/acceptance', {'scene_sources': list(pending.values())}, self.config_path)
            returned = set()
            for row in result.get('scenes', []):
                if row.get('state') != 'accepted' or row.get('authority') != 'production-service-task-record':
                    raise ValueError('Production service did not verify this scene')
                key = (row['task_id'], row['revision'])
                if key not in pending:
                    raise ValueError('Production service returned an unrequested scene')
                if 'retained_frames' in pending[key]:
                    row = {**row, '_requested_frames': pending[key]['retained_frames']}
                if 'native_episode_ids' in pending[key]:
                    row = {**row, '_requested_episodes': pending[key]['native_episode_ids']}
                self.receipts[key] = row
                returned.add(key)
            if pending.keys() != returned:
                raise ValueError('Production service omitted a required scene acceptance')
        return [self.receipts[(row['task_id'], row['revision'])] for row in sources]

    # 从数据记录的来源字段提取任务身份，取得相应生产验收回执。
    def for_record(self, record):
        return self.require([record.get('provenance') or {}])[0]
