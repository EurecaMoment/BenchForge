"""Read-only S1 estimate from accepted captures and optional candidate evidence."""
from collections import Counter, defaultdict
from math import isfinite
from pathlib import Path
import json

from capabilities.dataset_authoring.collection_recovery import candidate_identity
from capabilities.scene_authoring.contracts.layout_identity import receipt_layout
from capabilities.task_catalog.allocation import counts_for, instance_quotas
from capabilities.task_catalog.execution_support import episode_requirements, execution_template_id
from capabilities.task_catalog.observation_contracts import SENSOR_CHANNELS, observation_channels
from service_access.access_scope import current_access, workspace_path
from storage.confined_files import read_bytes


# Reuse the physical minimums of these fixed native replay programs. Other
# templates expose inventory without treating a generic view as a fitted slot.
_VIEW_REQUIREMENTS = {
    'C03-T01': (1, {'rgb'}, 'current_center', 1),
    'C09-T01': (1, {'rgb'}, 'geometry_parts', 2),
    'C27-T01': (2, {'rgb', 'depth'}, None, 0),
    'C29-T01': (3, {'rgb', 'depth'}, None, 0),
}
_LEDGER_LIMIT = 32 * 1024 * 1024


def _candidate_slots(path, templates, scenes):
    """Bound a task-authored ledger and count only conservative identity matches."""
    result = defaultdict(Counter)
    access = current_access()
    if not isinstance(path, str) or not access:
        return result, 'Candidate estimate requires a ledger in the verified conversation workspace.'
    try:
        source = workspace_path(path)
        content = read_bytes(Path(access.root_path).resolve(), source, limit=_LEDGER_LIMIT)
    except (OSError, ValueError):
        return result, 'Candidate ledger could not be read inside the verified workspace.'
    lines = content.splitlines()
    if len(lines) > 20000:
        return result, 'Candidate estimate supports at most 20000 ledger lines.'
    used = set()
    for line in lines:
        if not line.strip():
            continue
        tid = None
        try:
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get('template_id'), str):
                continue
            tid = row['template_id']
            if tid not in templates:
                continue
            stats = result[tid]
            origin = row.get('provenance') or row.get('s3_provenance')
            if not isinstance(origin, dict) or not isinstance(origin.get('task_id'), str) or type(origin.get('revision')) is not int:
                stats['invalid'] += 1
                continue
            scene = scenes.get((origin['task_id'], origin['revision']))
            if scene is None:
                stats['outside_frozen_sources'] += 1
                continue
            if (row.get('production_eligible') is False or row.get('non_production') is True
                    or scene.get('split') and row.get('split', scene['split']) != scene['split']):
                stats['invalid'] += 1
                continue
            if not isinstance(row.get('question_spec'), dict):
                stats['observation_rows_pending_admission'] += 1
                continue
            task, public = candidate_identity(templates[tid], {**row, 'provenance': origin}, source.parent)
            keys = {(tid, 'task', task), (tid, 'public', public)}
            if used.isdisjoint(keys):
                used.update(keys)
                stats['unique_slots'] += 1
            else:
                # This is one feasible count, with alternate candidates retained
                # in the ledger for formal admission and answer replay.
                stats['identity_collisions'] += 1
        except (ValueError, KeyError, TypeError, IndexError, OSError, RuntimeError):
            if tid in templates:
                result[tid]['invalid'] += 1
    return result, None


def _calibrated_views(scene, channels, field, object_count):
    cap = scene.get('capabilities') or {}
    objects = {obj['object_id'] for obj in cap.get('objects', ())
               if field and obj.get('verified', {}).get(field)}
    poses_by_tick = defaultdict(set)
    eligible = set()
    for view in cap.get('views', ()):
        camera = view.get('camera') or {}
        position = camera.get('position')
        if (not view.get('image') or not camera.get('K') or not camera.get('T_world_camera_usd')
                or not isinstance(position, (list, tuple)) or len(position) != 3
                or not all(type(value) in (int, float) and isfinite(value) for value in position)
                or not channels <= set(view.get('channels', ()))
                or len(objects.intersection(view.get('object_ids', ()))) < object_count):
            continue
        pose = tuple(round(value, 2) for value in position)
        eligible.add(pose)
        tick = view.get('step_id')
        if type(tick) in (int, float) and isfinite(tick):
            poses_by_tick[tick].add(pose)
    return eligible, poses_by_tick


def estimate_item_supply(plan, catalog, accepted, planned_new):
    counts = counts_for(plan['selections'])
    quotas = instance_quotas(plan['selections'])
    assessment = plan['assessment']
    source_index = {(row['task_id'], row['revision']): row for row in accepted}
    contracts = {row['id']: row for row in plan['template_contracts']}
    templates = {tid: {**catalog[tid], **contracts[tid]} for tid in counts}
    evidence = plan['inputs'].get('evidence')
    candidates, warning = _candidate_slots(evidence, templates, source_index) if evidence else ({}, None)
    per_template = {}
    for tid, count in counts.items():
        template = templates[tid]
        observation = template.get('observation_requirements') or {}
        channels = observation_channels(observation.get('channels', ()))
        required = episode_requirements(template, assessment.get('annotations', {}))
        base = execution_template_id(template)
        supported = _VIEW_REQUIREMENTS.get(base)
        views_needed, native_channels, field, object_count = supported or (1, {'rgb'}, None, 0)
        if quotas.get(tid, {}).get('conditions', {}).get('multi_view'):
            views_needed = max(views_needed, 2)
        static_channels = native_channels | (channels - SENSOR_CHANNELS)
        groups = {}
        layouts, inventory, captures, preparations = set(), [], [], []
        missing_inventory = 0
        for (task_id, revision), scene in source_index.items():
            layout = receipt_layout(scene)
            state = (layout, scene.get('state_fingerprint') or 'baseline')
            reference = {'task_id': task_id, 'revision': revision}
            if not scene.get('capabilities'):
                missing_inventory += 1
                continue
            poses, poses_by_tick = _calibrated_views(scene, static_channels, field, object_count)
            # Use disjoint pose groups as a conservative inventory. Views from
            # different ticks, states or revisions cannot complete one group.
            slots = poses if views_needed == 1 else max(poses_by_tick.values(), key=len, default=set())
            groups[state] = max(groups.get(state, 0), len(slots) // views_needed)
            if len(slots) >= views_needed:
                layouts.add(layout)
            inventory.append({**reference, 'eligible_calibrated_views': len(poses),
                                  'observation_groups': len(slots) // views_needed,
                                  'same_tick_views': max(map(len, poses_by_tick.values()), default=0),
                                  'accepted_native_episodes': sum(ep.get('succeeded') is True
                                      for ep in scene.get('native_episodes', ()))})
            if required['registered_trajectory'] or required['interactive_episode']:
                preparations.append(reference)
            elif len(slots) < views_needed:
                captures.append(reference)
        missing = []
        requests = []
        if required['registered_trajectory'] or required['interactive_episode']:
            missing.append('registered_template_episode')
            if preparations:
                requests.append({'action': 'collect_trajectories' if required['registered_trajectory']
                                 else 'replay_template_controller', 'scene_sources': preparations,
                                 'requirements': required, 'channels': sorted(channels)})
        elif captures:
            missing.append('calibrated_views')
            requests.append({'action': 'capture_views', 'scene_sources': captures,
                             'minimum_views_per_state': views_needed, 'channels': sorted(static_channels),
                             'same_tick': views_needed > 1,
                             'visible_measured_objects': {'minimum': object_count, 'field': field}})
        if missing_inventory:
            missing.append('accepted_capture_inventory')
        if planned_new:
            missing.append('planned_scene_acceptance')
        if not source_index and not planned_new:
            missing.append('accepted_scene_revision')
        if supported is None:
            missing.append('template_parameter_enumeration')
        missing.append('formal_question_admission')
        stats = candidates.get(tid, {})
        provisional = stats.get('unique_slots', 0)
        per_template[tid] = {
            'required_items': count, 'certified_items': 0,
            'items_without_provisional_candidate': max(0, count - provisional),
            'provisional_candidate_slots': provisional, 'candidate_stats': dict(stats),
            'planned_new_scenes': planned_new, 'accepted_observations': inventory,
            'accepted_sources_without_inventory': missing_inventory,
            'observed_states': sum(bool(groups_for_state) for groups_for_state in groups.values()),
            'estimated_observation_groups': (sum(groups.values()) if supported and inventory
                and not (required['registered_trajectory'] or required['interactive_episode']) else None),
            'eligible_calibrated_layouts': len(layouts),
            'observation_layout_shortfall': (max(0, quotas[tid]['layouts'] - len(layouts))
                if tid in quotas and supported and inventory
                and not (required['registered_trajectory'] or required['interactive_episode']) else None),
            'instance_quota': quotas.get(tid), 'missing_evidence': missing,
            'capture_requests': requests,
            'next': 'Validate a small template batch against the frozen sources and the formal answer program, then expand.',
        }
    return {'schema': 'benchforge.item-supply/v1', 'per_template': per_template,
            'scope': 'Accepted native capture inventory and provisional formal identities. '
                     'Only formal collection admission can certify a question.',
            **({'warnings': [warning]} if warning else {})}
