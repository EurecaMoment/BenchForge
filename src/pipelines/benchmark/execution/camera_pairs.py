"""Additional S3 observations from the same authorized native camera recording."""
from itertools import chain, combinations, islice
import re
from urllib.error import HTTPError

from service_access.production_receipts import retained_references


CAMERA_TEMPLATES = frozenset({'C15-T01', 'C15-T02', 'C15-T03'})


def unique_camera_tracks(assessment):
    """Respect plans that name the trajectory itself as a deduplication key."""
    rule = (assessment.get('dataset') or {}).get('deduplication')
    if not isinstance(rule, str):
        return False
    return any(re.search(r'\b(?:trajectory_id|native_episode_id)\b', clause, re.I)
               and re.search(r'\b(?:no duplicates?|unique(?: key)?|distinct|deduplicate)\b', clause, re.I)
               for clause in re.split(r'[.;\n]', rule))


def camera_episode_candidates(template, batch):
    """Accept grouped references only. Pixels and poses must come from authorized receipts."""
    keys = {'task_id', 'revision', 'native_episode_ids'}
    if (not template or not keys <= batch.keys() <= keys | {'split'}
            or not isinstance(batch['task_id'], str) or not batch['task_id']
            or type(batch['revision']) is not int or batch['revision'] < 0
            or not isinstance(batch['native_episode_ids'], list) or not batch['native_episode_ids']):
        raise ValueError('Camera collection or body recording needs task_id, revision and a nonempty list of native_episode_ids')
    for identifier in batch['native_episode_ids']:
        if not isinstance(identifier, str) or not re.fullmatch(r'trajectory-[0-9a-f]{32}', identifier):
            raise ValueError('Use registered native trajectory IDs returned by the collector')
        flag = 'camera_pair_from_episode' if template in CAMERA_TEMPLATES else 'body_frames_from_episode'
        yield {'template_id': template, 'row_id': f'{template}-{identifier}',
               **({'split': batch['split']} if 'split' in batch else {}),
               flag: True,
               'provenance': {'task_id': batch['task_id'], 'revision': batch['revision'],
                              'kind': 'simulation', 'native_episode_id': identifier}}


def body_frame_claim(origin, receipt):
    """Resolve a whole registered body recording without deriving a camera pair."""
    identifier = origin['native_episode_id']
    episode = next((row for row in receipt.get('native_episodes', ()) if row['id'] == identifier), None)
    if (not episode or not episode.get('succeeded') or not episode.get('path') or not episode.get('version')
            or episode.get('action') not in ('record_trajectory', 'physx_interaction')
            or not episode.get('motion_subject') or episode.get('camera_observation_sequence')):
        raise ValueError('A successful registered native body recording is required')
    refs = retained_references({'retained_frames': episode.get('frames', [])})
    if (not refs or len(refs) != len(episode['frames'])
            or any(not ref or ref['batch_id'] != identifier or not all(ref.values()) for ref in refs)
            or len({(ref['job_id'], ref['view_id']) for ref in refs}) != len(refs)):
        raise ValueError('Body recording requires distinct frames from the same registered episode')
    return {**origin, 'retained_frames': refs}


def camera_pair_claim(template, origin, receipt):
    """Select an ordered frame pair from a registered recording under this template's oracle."""
    identifier = origin.get('native_episode_id')
    episode = next((row for row in receipt.get('native_episodes', ()) if row['id'] == identifier), None)
    if (not episode or episode.get('action') != 'record_trajectory' or not episode.get('succeeded')
            or not episode.get('path') or not episode.get('version')):
        raise ValueError('A registered successful camera trajectory is required for this episode')
    refs = retained_references({'retained_frames': episode['frames']})
    if any(not ref or ref['batch_id'] != identifier or not all(ref.values()) for ref in refs):
        raise ValueError('The registered trajectory has incomplete camera frame references')
    for first, last in combinations(range(len(refs)), 2):
        claim = {**origin, 'retained_frames': [refs[first], refs[last]]}
        if _compatible(template, claim, episode):
            return claim
    raise ValueError(f'No ordered pair matches {template} in this registered trajectory')


def _unused_tracks(seeds):
    checked = set(seeds)
    for (tid, task, revision, _), (split, _, original, _) in seeds.items():
        for episode in original.get('camera_recordings', []):
            key = (tid, task, revision, episode['id'])
            if key not in checked:
                checked.add(key)
                yield key, (split, episode, original, set())


def _compatible(tid, source, episode):
    from capabilities.dataset_authoring.fixed_temporal import (
        Trajectory, camera_motion, camera_turn_label, combined_camera_components,
    )

    try:
        trajectory = Trajectory({'provenance': source}, {'native_episodes': [episode]})
        if tid == 'C15-T01':
            camera_motion(trajectory, {})
        elif tid == 'C15-T02':
            camera_turn_label(trajectory, {})
        else:
            combined_camera_components(trajectory)
    except (ValueError, OSError, KeyError, TypeError, IndexError):
        return False
    return True


def additional_pairs(seeds, receipts, counts, accepted, remaining, row_ids, *, distinct_tracks=False):
    """Run only after explicit rows. Never copy their question, answer, or role bindings."""
    candidates = _unused_tracks(seeds) if distinct_tracks else seeds.items()
    for (template_id, task, revision, identifier), (split, episode, original, used) in candidates:
        if remaining <= 0:
            return
        if accepted[template_id] >= counts[template_id]:
            continue
        frames = episode['frames']
        refs = retained_references({'retained_frames': frames})
        if any(not ref or ref['batch_id'] != identifier or not all(ref.values()) for ref in refs):
            continue
        source = {'kind': 'simulation', 'task_id': task, 'revision': revision,
                  'native_episode_id': identifier}
        indices = combinations(range(len(refs)), 2)
        if distinct_tracks:
            # The inventory is only a shortlist. Admission requires a fresh
            # exact receipt and the ordinary S3 checks below.
            compatible = ((a, b) for a, b in islice(indices, 256) if _compatible(template_id, {
                **source, 'retained_frames': [refs[a], refs[b]]}, episode))
            first_match = next(compatible, None)
            if first_match is None:
                continue
            indices = chain([first_match], compatible)
        # Request the complete set through the original service scope. A client
        # episode.frames list cannot grant access to any additional capture.
        try:
            receipt = receipts.for_record({'provenance': {**source, 'retained_frames': refs}})
        except (PermissionError, ValueError, HTTPError) as error:
            if isinstance(error, HTTPError) and error.code not in (400, 403, 404, 409):
                raise
            continue
        if any(receipt.get(key) != original.get(key) for key in (
                'task_id', 'revision', 'scene_group_id', 'layout_id', 'split', 'capture_token', 'source_directory')):
            continue
        fresh = next((item for item in receipt.get('native_episodes', ()) if item['id'] == identifier), None)
        if not fresh or fresh.get('version') != episode['version'] or fresh.get('path') != episode['path']:
            continue
        before = accepted[template_id]
        for first, last in indices:
            if distinct_tracks and accepted[template_id] > before:
                break
            if remaining <= 0:
                return
            if accepted[template_id] >= counts[template_id]:
                break
            row_id = f'{template_id}-{identifier}-{first}-{last}'
            jobs = (refs[first]['job_id'], refs[last]['job_id'])
            if row_id in row_ids or jobs in used:
                continue
            remaining -= 1
            origin = {**source, 'retained_frames': [refs[first], refs[last]]}
            yield {'template_id': template_id, 'split': split, 'row_id': row_id,
                   'provenance': origin}, receipt


def resolve_pair_media(row, origin):
    """Allow index-only RGB declarations only when both exact native identities agree."""
    media = row.get('media')
    if (row.get('template_id') not in CAMERA_TEMPLATES or not origin.get('native_episode_id')
            or not isinstance(media, list) or len(media) != 2 or not all(isinstance(v, dict) for v in media)):
        return row
    fields = {'role', 'frame', 'batch_id', 'job_id', 'view_id'}
    if (any(set(item) != fields or item['role'] != 'trajectory_rgb' or item['frame'] != role
            or item['batch_id'] != origin['native_episode_id']
            for item, role in zip(media, ('before', 'after')))
            or retained_references({'retained_frames': media}) != retained_references(origin)):
        raise ValueError('Ordered trajectory RGB references must exactly match the certified retained frame claims')
    return {**row, 'media': None}
