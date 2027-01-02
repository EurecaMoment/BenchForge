"""Read-only S1 estimate from accepted captures and optional candidate evidence."""
from collections import Counter, defaultdict
from math import isfinite
from pathlib import Path
import json

from capabilities.dataset_authoring.collection_recovery import candidate_identity
from capabilities.dataset_authoring.ledger_input import LEDGER_LIMIT, LEDGER_LINES
from capabilities.dataset_authoring.fixed_geometry import semantic_inventory
from capabilities.dataset_authoring.stock_object_views import (
    NATIVE_SEMANTIC_USD, SEMANTIC_ATTRIBUTES, SEMANTIC_PART_TEMPLATES, SEMANTIC_REQUIREMENTS,
    semantic_part_targets,
)
from capabilities.dataset_authoring.stock_metric_spans import SPAN_SOURCE_DOMAINS, span_source_targets
from capabilities.dataset_authoring.stock_visibility_variants import CONTAINER_PROGRAMS, container_targets
from capabilities.scene_authoring.contracts.layout_identity import receipt_layout
from capabilities.scene_library.operation_access import (
    TRAJECTORY_OPERATIONS, can_supply_episode, missing_operations,
)
from capabilities.task_catalog.allocation import counts_for, instance_quotas
from capabilities.task_catalog.measurement_roles import measurement_roles
from capabilities.task_catalog.execution_support import (
    NATIVE_QUESTION_TEMPLATES, STATIC_RGB_SOURCES, STATIC_INSTANCE_FAMILIES,
    episode_requirements, execution_template_id,
)
from capabilities.task_catalog.observation_contracts import SENSOR_CHANNELS, observation_channels
from service_access.access_scope import current_access, workspace_path
from storage.confined_files import read_bytes


# Reuse the physical minimums of these fixed native replay programs. Other
# templates expose inventory without treating a generic view as a fitted slot.
_VIEW_REQUIREMENTS = {
    **{tid: ({'rgb'}, 'current_center', 3 if family in ('axial_order', 'relative_box') else 2)
       for tid, family in STATIC_INSTANCE_FAMILIES.items()},
    'C03-T01': ({'rgb'}, 'current_center', 1),
    'C09-T01': ({'rgb'}, 'geometry_parts', 2),
    'C27-T01': ({'rgb', 'depth'}, None, 0),
    'C29-T01': ({'rgb', 'depth'}, None, 0),
}


def _target_values(receipt, attribute, *, directions=None):
    from capabilities.dataset_authoring.fixed_geometry import axis_aligned_solid_box, unique_entity_targets
    from capabilities.dataset_authoring.fixed_native import Capture, entity

    try:
        if attribute in SEMANTIC_REQUIREMENTS:
            return semantic_inventory(receipt, attribute, directions=directions)
        if attribute == 'certified_local_axis_geometry':
            from capabilities.dataset_authoring.native_axis import certified_extent_sources

            _, geometry = certified_extent_sources(receipt)
            if geometry is None:
                return []
            return sorted(Capture({}, Path('.'), receipt).entities())
        capture = Capture({}, Path('.'), receipt)
        if attribute == 'authored_semantic_part':
            try:
                capture.native_stage_file()
            except ValueError:
                return []
            return [f'{identifier}.{part}' for identifier, part in semantic_part_targets(capture)]
        entities = capture.entities()
        if attribute in CONTAINER_PROGRAMS:
            return container_targets(attribute, entities)
        if attribute in SPAN_SOURCE_DOMAINS:
            return span_source_targets(attribute, entities)
        if attribute == 'certified_surface_box':
            from capabilities.dataset_authoring.native_primitives import certified_surface_pairs

            return sorted({identifier for pair in certified_surface_pairs(entities) for identifier in pair})
        if attribute != 'axis_aligned_solid_box':
            return sorted(unique_entity_targets(entities, attribute))
        eligible = []
        unknown = False
        for identifier in entities:
            try:
                axis_aligned_solid_box(entity(entities, identifier))
            except (KeyError, TypeError, IndexError):
                unknown = True
            except ValueError:
                continue
            else:
                eligible.append(identifier)
        return None if unknown and len(eligible) < 2 else sorted(eligible)
    except (OSError, KeyError, TypeError, ValueError):
        return None


def _candidate_slots(path, templates, scenes):
    """Bound a task-authored ledger and count only conservative identity matches."""
    result = defaultdict(Counter)
    access = current_access()
    if not isinstance(path, str) or not access:
        return result, 'Candidate estimate requires a ledger in the verified conversation workspace.'
    try:
        source = workspace_path(path)
        content = read_bytes(Path(access.root_path).resolve(), source, limit=LEDGER_LIMIT)
    except (OSError, ValueError):
        return result, 'Candidate ledger could not be read inside the verified workspace.'
    lines = content.splitlines()
    if len(lines) > LEDGER_LINES:
        return result, f'Candidate estimate supports at most {LEDGER_LINES} ledger lines.'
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
            if row.get('production_eligible') is False or row.get('non_production') is True:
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


def estimate_item_supply(plan, catalog, accepted, planned_new, *, program_sources=None):
    counts = counts_for(plan['selections'])
    quotas = instance_quotas(plan['selections'])
    assessment = plan['assessment']
    source_index = {(row['task_id'], row['revision']): row for row in accepted}
    contracts = {row['id']: row for row in plan['template_contracts']}
    templates = {tid: {**catalog[tid], **contracts[tid]} for tid in counts}
    evidence = plan['inputs'].get('evidence')
    candidates, warning = _candidate_slots(evidence, templates, source_index) if evidence else ({}, None)
    per_template = {}
    infeasible_templates = []
    parameter_inventories = {}
    directions = set()
    motion_probes = {}
    program_counts = Counter((program_sources or {}).values())
    from capabilities.dataset_authoring.fixed_geometry import UNIQUE_TARGET_PARAMETERS
    from capabilities.dataset_authoring.fixed_native import has_native_geometry

    for tid, count in counts.items():
        template = templates[tid]
        observation = template.get('observation_requirements') or {}
        channels = observation_channels(observation.get('channels', ()))
        required = episode_requirements(template, assessment.get('annotations', {}))
        if template.get('world_program'):
            program = template['world_program']
            selected = {row['task_id'] for row in accepted if row.get('world_program') == program}
            planned = program_counts[tid]
            available = planned + len(selected - (program_sources or {}).keys())
            missing = ['formal_question_admission']
            if planned:
                missing.append('planned_scene_acceptance')
            if available < count:
                missing.append('program_observations')
            if not available and source_index and not planned_new:
                infeasible_templates.append({'template_id': tid, 'parameter': 'world program ' + str(program)})
            per_template[tid] = {
                'production_route': {'world_program': program, 'authoring_required': False,
                                     'pilot_items': min(count, 3)},
                'required_items': count, 'certified_items': 0, 'planned_new_scenes': planned,
                'estimated_observation_groups': available, 'instance_quota': quotas.get(tid),
                'items_without_provisional_candidate': max(0, count - available),
                'missing_evidence': missing, 'capture_requests': [],
                'next': ('Select more compatible observations or add authorized program_worlds recipes.'
                         if available < count else 'Run S2 acceptance and S3 certification on the frozen recipes.'),
            }
            continue
        base = execution_template_id(template)
        parameter_options = None
        domain = UNIQUE_TARGET_PARAMETERS.get(base)
        minimum = 1
        roles = measurement_roles(template)
        if 'solid_boxes' in roles:
            minimum = roles['solid_boxes']
            domain = (' and '.join(roles['solid_box_roles']), 'axis_aligned_solid_box')
        elif base == 'C01-T02':
            domain, minimum = ('A and B', 'certified_surface_box'), 2
        elif base == 'C07-T01':
            domain = ('object with certified local-axis geometry', 'certified_local_axis_geometry')
        elif base in SEMANTIC_ATTRIBUTES and 'operator_program' not in template:
            attribute = SEMANTIC_ATTRIBUTES[base]
            domain = (SEMANTIC_REQUIREMENTS[attribute], attribute)
        elif base in SEMANTIC_PART_TEMPLATES and 'operator_program' not in template:
            domain = ('authored semantic part', 'authored_semantic_part')
        elif base in CONTAINER_PROGRAMS and 'operator_program' not in template:
            domain = ('five-panel container with compatible solids', base)
        elif base in SPAN_SOURCE_DOMAINS and 'operator_program' not in template:
            description, minimum = SPAN_SOURCE_DOMAINS[base]
            domain = (description, base)
        if domain:
            parameter, attribute = domain
            if attribute not in parameter_inventories:
                parameter_inventories[attribute] = [
                    {'task_id': task, 'revision': revision,
                     'values': _target_values(scene, attribute, directions=directions)}
                    for (task, revision), scene in source_index.items()]
            parameter_options = {'parameter': parameter, 'attribute': attribute, 'sources': parameter_inventories[attribute]}
            if attribute == 'front_axis' and len(directions) == 1 and count > 1:
                parameter_options['diversity_warning'] = (
                    'Verified fronts occupy one dominant world direction. Vary the authorized source or use '
                    'view-relative measurements only if the request permits. Check answer diversity in the pilot.')
            if minimum > 1:
                parameter_options['minimum_distinct_values'] = minimum
            if (not planned_new and parameter_options['sources']
                    and all(row['values'] is not None and len(row['values']) < minimum
                            for row in parameter_options['sources'])):
                infeasible_templates.append({'template_id': tid, 'parameter': parameter})
        # A planning estimate may reserve extra map coverage. S3 enforces
        # only the fixed executable minimum for a single evidence row.
        views_needed = max(roles['minimum_views'], 3 if base == 'C29-T01' else 1)
        known_program = base in _VIEW_REQUIREMENTS or views_needed > 1
        native_channels, field, object_count = _VIEW_REQUIREMENTS.get(base, ({'rgb'}, None, 0))
        if quotas.get(tid, {}).get('conditions', {}).get('multi_view'):
            views_needed = max(views_needed, 2)
        static_channels = native_channels | (channels - SENSOR_CHANNELS)
        groups = {}
        layouts, inventory, captures, preparations = set(), [], [], []
        requires_geometry = base in NATIVE_SEMANTIC_USD and 'operator_program' not in template
        geometry_missing = []
        motion_sources = []
        operation_gaps = []
        needs_native = required['registered_trajectory'] or required['interactive_episode']
        unavailable = {(row['task_id'], row['revision']) for row in parameter_options['sources']
                       if row['values'] == []} if requires_geometry and parameter_options else set()
        missing_inventory = 0
        for (task_id, revision), scene in source_index.items():
            layout = receipt_layout(scene)
            state = (layout, scene.get('state_fingerprint') or 'baseline')
            reference = {'task_id': task_id, 'revision': revision}
            if requires_geometry and not has_native_geometry(scene):
                geometry_missing.append(reference)
                continue
            if (task_id, revision) in unavailable:
                continue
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
            if needs_native or len(slots) < views_needed:
                operations = TRAJECTORY_OPERATIONS if needs_native else ('capture', 'replay')
                unavailable_ops = missing_operations(scene, operations)
                if unavailable_ops:
                    operation_gaps.append({**reference, 'missing_operations': unavailable_ops,
                                           'dependencies': scene['operation_access'].get('missing', {})})
                    continue
            if (required.get('minimum_body_tracks') and not required['interactive_episode']
                    and not required['robot_locomotion'] and not required.get('require_physical_interaction')):
                from capabilities.scene_library.body_preview import motion_inventory

                references = required['minimum_body_tracks'] > 1
                key = (task_id, revision, references)
                if key not in motion_probes:
                    motion_probes[key] = motion_inventory(scene, references)
                probe = motion_probes[key]
                motion_sources.append({**reference, **probe})
                if probe['state'] == 'draft_available':
                    preparations.append(reference)
            elif required['registered_trajectory'] or required['interactive_episode']:
                preparations.append(reference)
            elif len(slots) < views_needed:
                captures.append(reference)
        missing = []
        requests = []
        if (needs_native and source_index and not planned_new
                and not any(can_supply_episode(scene) for scene in accepted)):
            infeasible_templates.append({'template_id': tid, 'parameter': 'authorized native trajectory or replay'})
        if required['registered_trajectory'] or required['interactive_episode']:
            missing.append('registered_template_episode')
            if motion_sources and not preparations:
                missing.append('automatic_motion_route')
            if preparations:
                requests.append({'action': 'collect_trajectories' if required['registered_trajectory']
                                 else 'replay_template_controller', 'scene_sources': preparations,
                                 'requirements': required, 'channels': sorted(channels)})
        elif captures:
            missing.append('calibrated_views')
            requests.append({'action': 'capture_views', 'scene_sources': captures,
                             'minimum_views_per_state': views_needed, 'channels': sorted(static_channels),
                             'same_tick': views_needed > 1,
                             **({'shared_view_target': roles['shared_view_target']} if 'shared_view_target' in roles else {}),
                             'visible_measured_objects': {'minimum': object_count, 'field': field}})
        if geometry_missing:
            missing.append('native_scene_geometry')
        if missing_inventory:
            missing.append('accepted_capture_inventory')
        if planned_new:
            missing.append('planned_scene_acceptance')
        if not source_index and not planned_new:
            missing.append('accepted_scene_revision')
        if not known_program:
            missing.append('template_parameter_enumeration')
        missing.append('formal_question_admission')
        stats = candidates.get(tid, {})
        provisional = stats.get('unique_slots', 0)
        automatic = (base in NATIVE_QUESTION_TEMPLATES and 'operator_program' not in template
                     and not plan['inputs'].get('question_groups'))
        auto_capture = (tid in STATIC_RGB_SOURCES and not planned_new and views_needed == 1
                        and not any(plan['inputs'].get(key) for key in
                                    ('question_groups', 'template_candidates', 'evidence'))
                        and not any(required[key] for key in ('registered_trajectory', 'interactive_episode', 'history_access')))
        per_template[tid] = {
            'production_route': {
                'static_seed_supported': auto_capture,
                'native_draft_supported': automatic,
                'instance_probe': STATIC_INSTANCE_FAMILIES.get(tid),
                'authoring_required': not automatic,
                'pilot_items': min(count, 3),
            },
            'required_items': count, 'certified_items': 0,
            'items_without_provisional_candidate': max(0, count - provisional),
            'provisional_candidate_slots': provisional, 'candidate_stats': dict(stats),
            'planned_new_scenes': planned_new, 'accepted_observations': inventory,
            'accepted_sources_without_inventory': missing_inventory,
            'observed_states': sum(bool(groups_for_state) for groups_for_state in groups.values()),
            'estimated_observation_groups': (sum(groups.values()) if known_program and inventory
                and not (required['registered_trajectory'] or required['interactive_episode']) else None),
            'eligible_calibrated_layouts': len(layouts),
            'observation_layout_shortfall': (max(0, quotas[tid]['layouts'] - len(layouts))
                if tid in quotas and known_program and inventory
                and not (required['registered_trajectory'] or required['interactive_episode']) else None),
            'instance_quota': quotas.get(tid), 'missing_evidence': missing,
            'capture_requests': requests,
            **({'operation_gaps': operation_gaps} if operation_gaps else {}),
            **({'requires_episode_source': True} if needs_native else {}),
            **({'motion_sources': motion_sources} if motion_sources else {}),
            **({'sources_without_native_geometry': geometry_missing} if geometry_missing else {}),
            **({'source_parameter_options': parameter_options} if parameter_options is not None else {}),
            'next': ('Reuse registered episodes, validate an authored route, or revise the approved roster '
                     'before automatic capture. The automatic search found no compatible draft.'
                     if motion_sources and not preparations else
                     'Validate a small template batch against the frozen sources and the formal answer program, then expand.'),
        }
    return {'schema': 'benchforge.item-supply/v1', 'per_template': per_template,
            'scope': 'Accepted native capture inventory and provisional formal identities. '
                     'Only formal collection admission can certify a question.',
            **({'infeasible_templates': infeasible_templates} if infeasible_templates else {}),
            **({'warnings': [warning]} if warning else {})}
