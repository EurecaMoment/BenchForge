"""Bind observations and deterministic answers to service-certified inputs."""
import json
import math
from pathlib import Path

from capabilities.dataset_authoring.legacy_answers import canonical_answer
from capabilities.dataset_authoring.measurement_roles import (
    camera_index, distance_targets, public_distance_answer, validate_parameters,
)
from capabilities.task_catalog.measurement_roles import DISTANCE_PROGRAMS
from capabilities.dataset_authoring.adapters import PARAMETER_GENERATORS, oracle
from capabilities.dataset_authoring.evidence_contract import (
    ReplayMismatch, NativeInputError, MissingNativeDerivation, MissingObservation,
    open_workspace_source, _certificate, observation_sources, retained_artifact,
)
from capabilities.dataset_authoring.replay_cache import cached_file
from capabilities.task_catalog.execution_support import (
    CAMERA_SELECTORS, DEPTH_LABELS, INTERACTIVE_PROGRAM_IDS, NATIVE_CENTER_COUNT,
    NATIVE_PROGRAM_INPUTS, PUBLIC_PROGRAM_IDS, TRAJECTORY_PROGRAM_INPUTS,
    camera_inputs, center_inputs, execution_template_id, fixed_program, template_program_binding,
)
from capabilities.scene_library.registered_episode_receipts import authored_camera_id
from service_access.access_scope import current_access, workspace_path
from service_access.production_receipts import approved_artifact_paths, retained_references
from storage.artifacts import read, select


CERTIFIED_CENTER_PROGRAMS = frozenset({'C01-T01', 'C04-T01', 'C04-T02', 'C11-T01'})
CERTIFIED_CENTER_BINDING_REVISION = 'certified-center-bindings/v2'


def executable_replay(template, derivation):
    """Check the same dispatch tables used by validate_source_binding at planning time."""
    from capabilities.dataset_authoring.fixed_constraints import PROGRAMS
    from capabilities.dataset_authoring.fixed_programs import PUBLIC_PROGRAMS
    from capabilities.dataset_authoring.fixed_native import NATIVE_PROGRAMS
    from capabilities.dataset_authoring.fixed_geometry import PROGRAMS as GEOMETRY_PROGRAMS
    from capabilities.dataset_authoring.fixed_temporal import PROGRAMS as TEMPORAL_PROGRAMS
    from capabilities.dataset_authoring.historical_views import PROGRAMS as HISTORY_PROGRAMS

    if template.get('world_program'):
        from capabilities.task_catalog.registry import world_program

        return (derivation.get('oracle') == 'world.v1'
                and world_program(template['world_program']) == template['world_program'])
    if 'operator_program' in template:
        return bool(template['operator_program']) and derivation.get('program') == template['operator_program']
    tid = template.get('base_template_id') or template['id']
    oracle_id = derivation['oracle']
    if oracle_id == 'parameter-oracle/v1':
        return tid in PARAMETER_GENERATORS
    if oracle_id != tid.lower() + '/v1':
        # Named calibrated measurements have dedicated replay branches.
        return oracle_id == fixed_program(tid)
    if tid in INTERACTIVE_PROGRAM_IDS or tid == 'C47-T01':
        return True
    if tid in TRAJECTORY_PROGRAM_INPUTS and tid not in HISTORY_PROGRAMS:
        return callable(TEMPORAL_PROGRAMS.get(tid))
    return any(callable(table.get(tid)) for table in
               (PUBLIC_PROGRAMS, PROGRAMS, NATIVE_PROGRAMS, GEOMETRY_PROGRAMS, HISTORY_PROGRAMS))


def _center_bindings(tid, parameters, capture):
    if tid == 'C11-T01':
        candidates = parameters.get('counting_set')
        if not isinstance(candidates, list) or not candidates:
            return None
        if len(candidates) != len(set(candidates)):
            raise NativeInputError('The public counting set must list distinct accepted entity IDs')
        identifiers = list(dict.fromkeys([parameters['anchor'], *candidates]))
    elif tid == 'C01-T01':
        identifiers = [parameters['A'], parameters['B']]
    elif tid in DISTANCE_PROGRAMS and {'anchor', 'objects'} <= parameters.keys():
        identifiers = distance_targets(parameters)
    else:
        return None
    if len(identifiers) < 2 or len(set(identifiers)) != len(identifiers):
        raise NativeInputError('The public targets must name distinct accepted entity IDs')
    path = (capture.root / 'evidence.json').resolve()
    if path not in capture.approved:
        return None
    entities = capture.entities()
    if any(identifier not in entities or entities[identifier].get('id') != identifier for identifier in identifiers):
        if tid in DISTANCE_PROGRAMS:
            raise NativeInputError('Bind every candidate and the separate anchor to accepted IDs or a camera_view.')
        return None  # Preserve explicit bindings for templates with legacy display names.
    return {'objects': center_inputs(path, identifiers)}


def certified_center_inputs(template, record, base, receipt):
    """Resolve the measured entity roles against a single accepted scene revision."""
    tid = execution_template_id(template)
    if tid not in CERTIFIED_CENTER_PROGRAMS or not receipt.get('source_directory'):
        return None
    from capabilities.dataset_authoring.fixed_native import Capture

    return _center_bindings(tid, record['parameters'], Capture(record, base, receipt))



def _certified_parameter_inputs(template, record, base, receipt, binding):
    """Build only bindings that are uniquely determined by accepted inputs."""
    tid = execution_template_id(template)
    provenance = record['provenance']
    if template['protocol']['interaction_required'] or tid == 'C47-T01' or 'operator_program' in template:
        return None
    if binding == tid.lower() + '/v1' and tid in (
            PUBLIC_PROGRAM_IDS | NATIVE_PROGRAM_INPUTS.keys() | TRAJECTORY_PROGRAM_INPUTS.keys()):
        return {}
    from capabilities.dataset_authoring.fixed_native import Capture

    parameters = record['parameters']
    capture = Capture(record, base, receipt)
    if tid in {'C03-T01', 'C06-T01', 'C07-T01', 'C07-T02'}:
        inputs = {}
        if tid in {'C03-T01', 'C06-T01'}:
            inputs['frame_id'] = capture.view(0, camera_only=True)['frame_id']
        if tid != 'C06-T01':
            name = parameters['object']
            entities = capture.entities()
            matches = [key for key, entity in entities.items() if entity.get('label') == name]
            identifier = name if name in entities else matches[0] if len(matches) == 1 else None
            if identifier is None:
                raise NativeInputError('Bind the public object to one exact accepted entity')
            inputs['entity_id'] = identifier
        return inputs
    if tid == 'C09-T01':
        return {}
    if tid == 'C01-T02':
        evidence = (capture.root / 'evidence.json').resolve()
        if evidence in capture.approved:
            return {}  # The two public roles select exact geometry in the accepted scene.
    if tid == 'C05-T01':
        if capture.references and any(capture.references):
            if len(capture.media) == 1 or 'media_index' in (provenance.get('derivation') or {}):
                return {}
            raise NativeInputError('Select the retained media_index for the declared camera')
        view = next((path for path in capture.media if path.stem == parameters['camera']), None)
        if view is None:
            raise NativeInputError('The declared camera must name its exact accepted public RGB frame')
        return {'inputs': {'camera': camera_inputs(capture.file(view.stem + '.json')),
                           'objects': center_inputs(capture.file('evidence.json'), [parameters['A'], parameters['B']])}}
    inputs = _center_bindings(tid, parameters, capture)
    return {'inputs': inputs} if inputs is not None else None


def checked_derivation(origin):
    """Check author input before reading recipe fields or filling missing defaults."""
    if not isinstance(origin, dict):
        raise NativeInputError('provenance must be an object')
    derivation = origin.get('derivation')
    if derivation is not None and not isinstance(derivation, dict):
        raise NativeInputError('provenance.derivation must be an object. Supply the replay recipe '
                               'or omit it when the certified source can derive the inputs.')
    return derivation


def fill_certified_derivation_source(record, template, receipt, base=None):
    """Resolve the declared program against the accepted scene source."""
    origin = record.get('provenance')
    derivation = checked_derivation(origin)
    binding = template_program_binding(template)
    if not binding:
        return
    record.setdefault('oracle_version', binding)
    if base is not None and record['oracle_version'] == binding and (
            derivation is None or derivation.get('oracle', binding) == binding):
        # Preserve explicit input selectors. Only fill a missing recipe.
        if derivation is None or not (derivation.keys() - {'schema', 'oracle', 'media_index'}):
            inputs = _certified_parameter_inputs(template, record, base, receipt, binding)
            if inputs is not None:
                derivation = origin['derivation'] = {**inputs, **(derivation or {}), 'oracle': binding}
    if isinstance(derivation, dict) and derivation.get('oracle') == binding:
        derivation.setdefault('schema', 'benchforge.native-derivation/v1')
    if not origin.get('path'):
        source = Path(receipt['source_directory']).resolve() / 'capture' / 'evidence.json'
        if str(source) in receipt.get('artifacts', ()):
            origin['path'] = str(source)
    if origin.get('path'):
        origin.setdefault('kind', 'simulation')


def require_automatic_replay(record, template, receipt):
    """Classify a missing inherited replay separately from an invalid authored answer."""
    origin = record.get('provenance') or {}
    if (record.get('derive_answer') is not True or 'answer_selector' in record
            or 'retained_interaction' in record or 'operator_program' in template
            or not record.get('evidence_row_id') or not origin.get('native_episode_id')
            or type(origin.get('revision')) is not int or origin['revision'] != receipt.get('revision')
            or origin.get('task_id') != receipt.get('task_id')):
        return
    adapter = execution_template_id(template)
    if adapter not in INTERACTIVE_PROGRAM_IDS:
        return
    from capabilities.dataset_authoring.scene_navigation_goals import require_goal_reference

    require_goal_reference(adapter, origin)
    if origin.get('derivation') is None:
        from capabilities.dataset_authoring.evidence_dependency import EvidenceDependencyError

        raise EvidenceDependencyError(
            'The bound observation lacks an executed replay recipe. Recover its registered episode '
            'with provenance.derivation, or bind a separate measured answer and answer_selector.',
            'native_replay_reference')


def _replay_episode(record, template, receipt):
    """Resolve a single executed, authorized episode before deriving an interactive answer."""
    origin = record['provenance']
    recipe = origin.get('derivation')
    if (record.get('derive_answer') is not True or 'operator_program' in template
            or 'retained_interaction' in record or 'answer_selector' in record
            or execution_template_id(template) not in INTERACTIVE_PROGRAM_IDS
            or not isinstance(recipe, dict) or not origin.get('native_episode_id')
            or origin.get('task_id') != receipt.get('task_id')
            or type(origin.get('revision')) is not int or origin['revision'] != receipt.get('revision')):
        raise MissingNativeDerivation(
            'Automatic interaction answers need a certified native reference. Bind evidence_row_id to an '
            'executed episode and inherit its recipe, or supply a measured answer with answer_selector.')
    episodes = [entry for entry in receipt.get('native_episodes', ())
                if entry.get('id') == origin['native_episode_id'] and entry.get('succeeded')]
    if len(episodes) != 1 or not episodes[0].get('path'):
        raise MissingNativeDerivation('Select one successful registered episode from this accepted scene revision')
    binding = template_program_binding(template)
    if (not binding or recipe.get('schema') != 'benchforge.native-derivation/v1'
            or recipe.get('oracle') != binding or type(recipe.get('turn')) is not int
            or record.get('oracle_version', binding) != binding):
        raise MissingNativeDerivation(
            f'Inherit the certified S3 replay with oracle_version={binding} and an executed turn. '
            'Omit provenance.path and provenance.derivation when using evidence_row_id. '
            'Write question_spec with stem, context, conditions, options, response, media_labels and '
            'parameter_bindings. Request one control action at the selected turn.')
    return episodes[0]


def prepare_certified_answer(record, template, base, receipt):
    """Use the registered oracle when the author supplies no separate answer file."""
    if 'provenance' in record:
        checked_derivation(record['provenance'])
    if template.get('world_program'):
        return record.get('derive_answer') is True and 'answer_selector' not in record
    if execution_template_id(template) == 'C47-T01':
        return False
    if 'answer_selector' in record:
        # A supplied answer still needs an independent replay. Resolve only
        # unambiguous static inputs, preserving the author's source and value.
        origin = record['provenance']
        if (isinstance(record['answer_selector'], str) and origin.get('path')
                and 'derivation' not in origin and not template['protocol']['interaction_required']
                and 'operator_program' not in template and record.get('oracle_version')
                and record['oracle_version'] == template_program_binding(template)):
            inputs = _certified_parameter_inputs(template, record, base, receipt, record['oracle_version'])
            if inputs is not None:
                origin['derivation'] = {'schema': 'benchforge.native-derivation/v1',
                                        'oracle': record['oracle_version'], **inputs}
        return False
    if record.get('derive_answer') is False:
        return False
    if template['protocol']['interaction_required']:
        if record.get('derive_answer') is not True:
            return False
        episode = _replay_episode(record, template, receipt)
        origin = record['provenance']
        if origin.get('path') and (Path(base) / origin['path']).resolve() != Path(episode['path']):
            raise MissingNativeDerivation(
                'Omit provenance.path for automatic interaction replay. The registered episode supplies the source.')
        origin['path'] = episode['path']
        origin.setdefault('kind', 'simulation')
        record.setdefault('oracle_version', origin['derivation']['oracle'])
        return True
    if 'derive_answer' in record and record['derive_answer'] is not True:
        return False
    fill_certified_derivation_source(record, template, receipt, base)
    return record.get('derive_answer') is True or bool(record['provenance'].get('derivation'))


def _retained_input(node, refs, receipt, dependencies, cache):
    """Resolve one oracle input against the same media slot's private native frame."""
    index, name, selector = node['media_index'], node['artifact'], node['selector']
    if type(index) is not int or not 0 <= index < len(refs) or refs[index] is None:
        raise ValueError('Retained oracle input must reference a bound media index')
    cert = _certificate(receipt, refs[index])
    dependencies.add(Path(cert['receipt_path']))
    if name == 'frame.json':
        return select(cert['frame'], selector)
    path = retained_artifact(cert, name)
    dependencies.add(path)
    if name == 'labels.json':
        if path not in cache:
            cache[path] = cached_file(path, 'native_json', lambda: read(path))
        return select(cache[path], selector)
    # Read only the required channel. A pixel can be scalar or a normal vector.
    import numpy as np
    parts = selector.split('/')
    if (len(parts) not in (4, 5) or parts[0] or parts[1] not in
            ('depth_m', 'range_m', 'normal_world', 'instance_id', 'semantic_id', 'valid')
            or not all(part.isascii() and part.isdecimal() for part in parts[2:])):
        raise ValueError('Retained array selector must identify /channel/row/column with an optional component')
    key = (path, parts[1])
    if key not in cache:
        def load():
            from storage.capture_arrays import load_capture_array

            with load_capture_array(path) as arrays:
                return arrays[parts[1]]
        cache[key] = cached_file(path, 'native_arrays', load, binding=parts[1], capacity=8)
    return cache[key][tuple(map(int, parts[2:]))].tolist()


def _radius_count(native_inputs, parameters):
    radius = parameters['radius']
    if type(radius) not in (int, float) or not math.isfinite(radius) or radius <= 0:
        raise ValueError('Native radius count requires a positive finite radius in metres')
    centers = {}
    for item in native_inputs['objects']:
        identifier, center = item['id'], item['center']
        if (not isinstance(identifier, str) or not identifier or identifier in centers
                or not isinstance(center, list) or len(center) != 3
                or not all(type(value) in (int, float) and math.isfinite(value) for value in center)):
            raise ValueError('Native radius count requires distinct entity IDs and finite 3D centers')
        centers[identifier] = center
    if parameters['anchor'] not in centers:
        raise NativeInputError(f"inputs.objects must include parameters.anchor={parameters['anchor']!r} "
                               "with its accepted center. Replay excludes it after measuring distances.")
    anchor = centers.pop(parameters['anchor'])
    if 'counting_set' in parameters and set(parameters['counting_set']) != centers.keys():
        raise NativeInputError('Replayed native centers must match the complete public counting set')
    return {'value': sum(math.dist(anchor, center) <= radius for center in centers.values())}


# Verify that answers come directly from accepted files or can be precisely recomputed by supported judges from all accepted inputs.
def _camera_depth_order(native_inputs, parameters):
    camera = native_inputs['camera']
    if (camera['id'] != parameters['camera'] or camera['matrix_layout'] != 'usd_row_vectors'
            or camera['depth_kind'] != 'optical_axis_z_m'
            or camera['convention'] != 'USD camera -Z forward +Y up'):
        raise ValueError('Depth comparison requires the designated calibrated USD frame')
    first, second = native_inputs['objects']
    if (first['id'], second['id']) != (parameters['A'], parameters['B']) or first['id'] == second['id']:
        raise ValueError('Depth comparison targets must match the two public object IDs')
    matrix = camera['transform']
    origin = matrix[3][:3]
    forward = [-axis for axis in matrix[2][:3]]
    epsilon = parameters['epsilon']
    if (not math.isclose(math.hypot(*forward), 1.0, abs_tol=1e-5)
            or not math.isfinite(epsilon) or epsilon < 0):
        raise ValueError('Depth ordering requires a unit optical axis and a finite tolerance')
    depths = [sum((value-origin[i])*forward[i] for i,value in enumerate(obj['center'])) for obj in (first,second)]
    if any(not math.isfinite(value) or value <= 0 for value in depths):
        raise ValueError('Both objects must be in front of the selected camera')
    delta = depths[0] - depths[1]
    if abs(delta) <= epsilon:
        return {'label': DEPTH_LABELS[2]}
    return {'label': DEPTH_LABELS[0] if delta < 0 else DEPTH_LABELS[1]}


_DERIVE_ANSWER = object()


def derive_source_answer(template, record, base, receipt):
    """Run a registered answer program on a declared set of existing observations."""
    binding = template_program_binding(template)
    base_id = execution_template_id(template)
    if template.get('world_program'):
        return validate_source_binding(template, record, base, receipt, _DERIVE_ANSWER)
    if template['protocol']['interaction_required']:
        episode = _replay_episode(record, template, receipt)
        if record['provenance'].get('path') != episode['path']:
            raise MissingNativeDerivation('Use the registered episode as the interaction replay source')
    if not binding or base_id == 'C47-T01':
        raise MissingNativeDerivation('Automatic answers require a fixed replay program over existing observations')
    if record.get('oracle_version') != binding:
        raise MissingNativeDerivation('Use the registered oracle_version for ' + template['id'])
    return validate_source_binding(template, record, base, receipt, _DERIVE_ANSWER)


def validate_source_binding(template, record, base, receipt, answer, *, require_replay=False):
    """Return every source that must remain unchanged after S3 validation.

    The template selects the answer program. The submitted declaration binds its
    inputs to the public problem or to evidence accepted by the scene service.
    """
    validate_parameters(template, record.get('parameters'))
    provenance = record.get('provenance')
    derivation = checked_derivation(provenance) or {}
    source = Path(provenance['path'])
    source = source.resolve() if source.is_absolute() else (Path(base) / source).resolve()
    if template.get('world_program'):
        from capabilities.dataset_authoring.world_program import verify_world_observation
        from capabilities.dataset_authoring.world_replay import world_answer

        program_file = verify_world_observation(template, record, receipt, base)
        # S4 freezes the derived value in a separate answer ledger. S5 verifies
        # that value by replaying the accepted program with the same parameters.
        if answer is _DERIVE_ANSWER and source != program_file:
            raise MissingNativeDerivation('Bind the answer to the accepted world program')
        replayed = world_answer(template, record['parameters'])
        if answer is _DERIVE_ANSWER:
            return replayed, {program_file}
        if json.dumps(replayed, sort_keys=True, allow_nan=False) != json.dumps(answer, sort_keys=True, allow_nan=False):
            raise ReplayMismatch('World answer differs from the replayed program')
        return {source, program_file}
    if 'operator_program' in template:
        from capabilities.task_catalog.composed_templates import program_binding

        binding = program_binding(template['id'])
        if (derivation.get('schema') != 'benchforge.native-derivation/v1'
                or derivation.get('oracle') != binding or record.get('oracle_version') != binding):
            raise MissingNativeDerivation('Use the published answer program for ' + template['id'])
        if template['protocol']['interaction_required']:
            from capabilities.dataset_authoring.pipeline_interaction import answer_from_trace, replay_template
            from capabilities.task_catalog.interactive_programs import controller_id

            episode = replay_template(template, record['parameters'], derivation, derivation.get('actions'))
            replayed = answer_from_trace(controller_id(template), episode, derivation.get('turn'))
            dependencies = set()
        else:
            from capabilities.dataset_authoring.composed_execution import execute_static

            replayed, dependencies = execute_static(template, record, base, receipt)
        dependencies.add(source)
        if answer is _DERIVE_ANSWER:
            return replayed, dependencies
        if replayed != canonical_answer(template.get('base_template_id', template['id']), answer):
            raise ReplayMismatch(f"Answer differs from fixed replay for {template['id']}")
        return dependencies
    parent = template.get('base_template_id')
    binding = fixed_program(template['id'])
    if parent:
        template = {**template, 'id': parent}
    if not binding:
        raise MissingNativeDerivation(
            f"No fixed answer program is registered for {template['id']}.")
    # Legacy accepted analytic records already carry all inputs in the public
    # problem. Recompute with their registered program, even without selectors.
    analytic_fields = {
        'C43-T01': ('distance', 'speed'),
        'C44-T01': ('height', 'gravity'),
    }.get(template['id'])
    if not derivation and analytic_fields and source in approved_artifact_paths(receipt):
        replayed = oracle(template['id'], {key: record['parameters'][key] for key in analytic_fields})
        if answer is _DERIVE_ANSWER:
            return replayed, {source}
        if replayed != answer:
            raise ReplayMismatch(f"Answer differs from fixed replay for {template['id']}")
        return {source}
    if derivation.get('schema') != 'benchforge.native-derivation/v1' or derivation.get('oracle') != binding:
        raise MissingNativeDerivation(
            f"Answer requires fixed replay for {template['id']} even when covered by the service acceptance. "
            f"Set provenance.derivation with schema "
            f"benchforge.native-derivation/v1 and oracle={binding}.")
    if template['id'] == 'C01-T02':
        from capabilities.dataset_authoring.native_primitives import solid_box_surface_gap, surface_capture

        if (capture := surface_capture(record, base, receipt)) is not None:
            replayed = solid_box_surface_gap(capture, record['parameters'])
            if answer is _DERIVE_ANSWER:
                return replayed, {source} | capture.dependencies
            if replayed != canonical_answer(template['id'], answer):
                raise ReplayMismatch(f"Answer differs from fixed surface replay for {template['id']}")
            return {source} | capture.dependencies
    if binding == template['id'].lower() + '/v1':
        from capabilities.dataset_authoring.fixed_constraints import PROGRAMS
        from capabilities.dataset_authoring.fixed_programs import PUBLIC_PROGRAMS

        dependencies = {source}
        parameters = record['parameters']
        task_id = template['id']
        if task_id in INTERACTIVE_PROGRAM_IDS:
            from capabilities.dataset_authoring.pipeline_interaction import answer_from_trace, interaction_turn
            from capabilities.task_catalog.interactive_programs import SYMBOLIC_EPISODES

            if task_id in ('C77-T02', 'C77-T03') and 'native_goal' in derivation:
                from capabilities.dataset_authoring.scene_navigation_goals import validate_goal

                result, measured = validate_goal(task_id, record, base, receipt, template.get('observation_requirements'))
                dependencies.update(measured)
                replayed = answer_from_trace(task_id, result, derivation.get('turn'))
            elif task_id == 'C77-T01' and provenance.get('native_episode_id'):
                from capabilities.dataset_authoring.scene_navigation import validate_native_reference

                requirements = template.get('observation_requirements')
                result, native_dependencies = validate_native_reference(
                    record, base, receipt, derivation, requirements=requirements,
                    require_initial_goal=bool((requirements or {}).get('require_physical_interaction')))
                dependencies.update(native_dependencies)
                replayed = answer_from_trace(task_id, result, derivation.get('turn'))
            elif task_id == 'C77-T01' and 'native_navigation' in derivation:
                raise MissingNativeDerivation('Scene navigation requires native registered reference evidence')
            elif task_id in ('C80-T01', 'P006-T01') and 'native_exploration' in derivation:
                from capabilities.dataset_authoring.scene_exploration import validate_exploration_reference

                result, native_dependencies = validate_exploration_reference(
                    task_id, record, base, receipt, derivation, requirements=template.get('observation_requirements'))
                dependencies.update(native_dependencies)
                replayed = answer_from_trace(task_id, result, derivation.get('turn'))
            elif task_id == 'P005-T01' and 'native_information' in derivation:
                from capabilities.dataset_authoring.scene_information import validate_information_reference

                result, native_dependencies = validate_information_reference(
                    record, base, receipt, derivation, requirements=template.get('observation_requirements'))
                dependencies.update(native_dependencies)
                replayed = answer_from_trace(task_id, result, derivation.get('turn'))
            elif answer is _DERIVE_ANSWER:
                raise MissingNativeDerivation('Automatic interaction answers require an independently verified native replay')
            elif task_id in SYMBOLIC_EPISODES and (template.get('observation_requirements') or {}).get('require_physical_interaction'):
                raise MissingNativeDerivation('Physical inquiry requires native registered movement and observed facts')
            else:
                replayed = interaction_turn(task_id, parameters, derivation)
                if task_id in ('C77-T02', 'C80-T03'):
                    from capabilities.dataset_authoring.grid_episodes import validate_grid_views

                    dependencies.update(validate_grid_views(task_id, record, base, receipt, derivation['seed']))
        elif task_id == 'C47-T01':
            from capabilities.dataset_authoring.physx_episodes import release_outcome

            replayed = release_outcome(parameters)
        elif task_id == 'C75-T03' and (template.get('observation_requirements') or {}).get('native_object_lifecycle'):
            from capabilities.dataset_authoring.fixed_temporal import Trajectory

            trajectory = Trajectory(record, receipt)
            native = json.loads(trajectory.path.read_bytes())['trajectory']
            if not native or any('object_inventory' not in row for row in native):
                raise ValueError('C75-T03 requires a native full object inventory at every registered tick')
            inventories = [[path.rsplit('/Objects/', 1)[1] for path in row['object_inventory']]
                           for row in trajectory.public()]
            if not any(row.get('lifecycle_changes') for row in native[1:]):
                raise ValueError('C75-T03 requires acknowledged native object lifecycle actions after the initial inventory')
            if [sorted(row) for row in parameters['history']] != [sorted(row) for row in inventories]:
                raise ValueError('Public history differs from the registered native full object inventories')
            replayed = PROGRAMS[task_id]({**parameters, 'history': inventories})
            dependencies.add(trajectory.path)
        elif task_id in ('C74-T01', 'C74-T03') and provenance.get('native_episode_id') and (
                provenance.get('require_physical_interaction') or
                (template.get('observation_requirements') or {}).get('require_physical_interaction')):
            from capabilities.dataset_authoring.fixed_native import Capture
            from capabilities.dataset_authoring.fixed_temporal import Trajectory, native_region_history

            trajectory = Trajectory(record, receipt)
            capture = Capture(record, base, receipt)
            replayed = native_region_history(trajectory, capture, parameters)
            if task_id == 'C74-T03':
                replayed = PROGRAMS[task_id](parameters)
            dependencies.update(capture.dependencies | {trajectory.path})
        elif task_id in {'C72-T02', 'C72-T03', 'C74-T02'}:
            from capabilities.dataset_authoring.fixed_native import Capture
            from capabilities.dataset_authoring.fixed_temporal import Trajectory
            from capabilities.dataset_authoring.historical_views import PROGRAMS as HISTORY_PROGRAMS

            trajectory = Trajectory(record, receipt)
            capture = Capture(record, base, receipt)
            replayed = HISTORY_PROGRAMS[task_id](trajectory, capture, parameters)
            dependencies.update(capture.dependencies | {trajectory.path})
        elif task_id == 'C72-T01' and provenance.get('native_episode_id'):
            from capabilities.dataset_authoring.fixed_native import Capture
            from capabilities.dataset_authoring.fixed_temporal import Trajectory, historic_location

            trajectory = Trajectory(record, receipt)
            capture = Capture(record, base, receipt)
            replayed = historic_location(trajectory, capture, parameters)
            dependencies.update(capture.dependencies | {trajectory.path})
        elif task_id in PUBLIC_PROGRAMS:
            replayed = PUBLIC_PROGRAMS[task_id](parameters)
        elif task_id in TRAJECTORY_PROGRAM_INPUTS:
            from capabilities.dataset_authoring.fixed_temporal import PROGRAMS as TEMPORAL_PROGRAMS, Trajectory

            trajectory = Trajectory(record, receipt)
            replayed = TEMPORAL_PROGRAMS[task_id](trajectory, parameters)
            dependencies.add(trajectory.path)
        elif task_id in PROGRAMS:
            replayed = PROGRAMS[task_id](parameters)
        else:
            from capabilities.dataset_authoring.fixed_native import Capture, NATIVE_PROGRAMS

            from capabilities.dataset_authoring.fixed_geometry import PROGRAMS as GEOMETRY_PROGRAMS

            capture = Capture(record, base, receipt)
            program = (NATIVE_PROGRAMS | GEOMETRY_PROGRAMS)[task_id]
            replayed = program(capture, parameters)
            dependencies.update(capture.dependencies)
            if capture.measurement_proof and (answer is _DERIVE_ANSWER or replayed == canonical_answer(task_id, answer)):
                record['_measurement_proof'] = {
                    **capture.measurement_proof, 'oracle': binding,
                    'evidence_id': record.get('evidence_id'),
                    'scene_task_id': provenance.get('task_id'), 'scene_revision': provenance.get('revision'),
                }
        if answer is _DERIVE_ANSWER:
            return replayed, dependencies
        if replayed != canonical_answer(task_id, answer):
            raise ReplayMismatch(f"Answer differs from fixed replay for {template['id']}")
        return dependencies
    approved = approved_artifact_paths(receipt)
    dependencies = {source}
    refs = retained_references(provenance)
    cache = {}
    derive = answer is _DERIVE_ANSWER

    def accepted_path(name, capture_file=None):
        path = Path(name)
        requested = Path(base) / path
        resolved = requested.resolve()
        if resolved in approved:
            return resolved
        if not path.is_absolute():
            service_path = (Path(receipt['source_directory']) / path).resolve()
            if service_path in approved:
                return service_path
        access = current_access()
        if (capture_file and access and receipt.get('authority') == 'production-service-task-record'
                and receipt.get('state') == 'accepted' and path.parts[-2:] == ('capture', capture_file)):
            # An isolated task may mount this capture path only for the life of
            # its worker. Read the certified source, never the task-local copy.
            canonical = Path(receipt['source_directory']).resolve() / 'capture' / capture_file
            tasks = Path(access.root_path).resolve() / 'tasks'
            if canonical in approved and resolved.is_relative_to(tasks):
                if workspace_path(requested, must_exist=False).is_relative_to(tasks):
                    return canonical
        raise NativeInputError('Derived answer inputs must reference accepted native fields. '
                               'Use capture-relative paths or original_source_path from the scene evidence receipt.')

    def resolve(node, capture_file=None):
        if isinstance(node, dict) and set(node) == {'media_index', 'artifact', 'selector'}:
            return _retained_input(node, refs, receipt, dependencies, cache)
        if isinstance(node, dict) and set(node) == {'path', 'selector'}:
            path = accepted_path(node['path'], capture_file)
            dependencies.add(path)
            if path not in cache:
                cache[path] = cached_file(path, 'native_json', lambda: read(path))
            try:
                return select(cache[path], node['selector'])
            except (KeyError, IndexError, TypeError) as error:
                raise NativeInputError(f"Selector {node['selector']!r} is absent or invalid in {path.name}") from error
        if isinstance(node, dict) and node:
            return {key: resolve(value, capture_file) for key, value in node.items()}
        if isinstance(node, list) and node:
            return [resolve(value, capture_file) for value in node]
        raise NativeInputError('Each derived oracle input needs a native JSON selector with path and selector. '
                               'For an automatically bound program, provide public parameters and omit explicit selectors.')

    def native_object_centers(nodes):
        if not isinstance(nodes, list):
            raise NativeInputError('inputs.objects must be a list of accepted entity ID and center bindings')
        path = Path(receipt['source_directory']).resolve() / 'capture' / 'evidence.json'
        result = []
        for node in nodes:
            if not isinstance(node, dict) or set(node) != {'id', 'center'}:
                raise NativeInputError('Each inputs.objects entry needs an accepted id and center selector')
            if any(not isinstance(leaf, dict) or set(leaf) != {'path', 'selector'} for leaf in node.values()):
                raise NativeInputError('Each entity ID and center needs a path and selector')
            identifier = resolve(node['id'], path.name)
            if not isinstance(identifier, str) or not identifier:
                raise NativeInputError('Center selectors must refer to an accepted entity ID')
            expected, = center_inputs(path, [identifier])
            if node['id']['selector'] != expected['id']['selector']:
                accepted_path(node['id']['path'])  # Only an approved source can use a legacy ID selector.
            center = node['center']
            if accepted_path(center['path'], path.name) != path:
                raise NativeInputError('Entity center bindings must use the accepted scene capture')
            if center['selector'] != expected['center']['selector']:
                raise NativeInputError(f'center selector for {identifier!r} must be {expected["center"]["selector"]!r}')
            result.append({'id': identifier, 'center': resolve(center, path.name)})
        return result

    def native_field(name):
        inputs = derivation.get('inputs')
        nested = inputs.get(name) if isinstance(inputs, dict) else None
        direct = derivation.get(name)
        values = [resolve(value) if isinstance(value, dict) else value
                  for value in (direct, nested) if value is not None]
        if len(values) == 2 and values[0] != values[1]:
            raise NativeInputError(f'Conflicting native input bindings for {name}')
        return values[0] if values else None

    def include_native(result):
        if derive:
            replayed, sources = result
            return replayed, dependencies | sources
        return dependencies | result

    if binding != 'parameter-oracle/v1':
        view_oracles = {'C03-T01': 'native-camera-distance/v1', 'C06-T01': 'native-pixel-depth-groups/v1'}
        if template['id'] in view_oracles and derivation.get('oracle') == view_oracles[template['id']]:
            from capabilities.dataset_authoring.native_view_measurements import validate_native_view
            fields = {**derivation, 'frame_id': native_field('frame_id'), 'entity_id': native_field('entity_id')}
            return include_native(validate_native_view(template, record, base, receipt, fields, answer, derive=derive))
        if template['id'] == 'C07-T02' and derivation.get('oracle') == 'native-longest-span/v1':
            from capabilities.dataset_authoring.native_axis import validate_longest_span
            return include_native(validate_longest_span(record, receipt, native_field('entity_id'), answer, derive=derive))
        if derivation.get('oracle') == 'native-mesh-axis/v1':
            from capabilities.dataset_authoring.native_axis import validate_mesh_axis
            return include_native(validate_mesh_axis(template, record, receipt, native_field('entity_id'), answer, derive=derive))
        if derivation.get('oracle') == 'native-mesh-size-order/v1':
            from capabilities.dataset_authoring.native_axis import validate_mesh_size_order
            return include_native(validate_mesh_size_order(template, record, receipt, answer, derive=derive))
    native_count = template['id'] == 'C11-T01' and derivation.get('oracle') == NATIVE_CENTER_COUNT
    camera_depth_order = template['id'] == 'C05-T01' and derivation.get('oracle') == 'native-camera-depth-order/v1'
    parameter_oracle = template['id'] in PARAMETER_GENERATORS and derivation.get('oracle') == 'parameter-oracle/v1'
    if derivation.get('schema') != 'benchforge.native-derivation/v1' or not (parameter_oracle or native_count or camera_depth_order):
        raise MissingNativeDerivation(
            'Answer source is not covered by the service acceptance and has no supported native derivation. '
            'Set provenance.derivation on the evidence record with schema=benchforge.native-derivation/v1, '
            'a supported oracle for this template, and its accepted input references.')

    try:
        if camera_depth_order and refs and any(refs):
            from capabilities.dataset_authoring.fixed_native import Capture

            capture = Capture(record, base, receipt)
            index = derivation.get('media_index', 0)
            if type(index) is not int or not 0 <= index < len(refs) or refs[index] is None:
                raise NativeInputError('Retained depth comparison needs the selected retained media_index')
            view = capture.view(index)
            ref = refs[index]
            certificate = _certificate(receipt, ref)
            frame = certificate['frame']
            if Path(certificate.get('receipt_path', '')).name == 'episode.json':
                # A trajectory's view_id is the ordinal in its native capture,
                # independent of the authored camera selected for the question.
                native_camera = frame.get('native_camera')
                scene_view = authored_camera_id(native_camera)
                possible = {native_camera, scene_view} - {None}
                program = Path(receipt['source_directory']).resolve() / 'program.json'
                if scene_view and program in approved:
                    position = int(scene_view.removeprefix('view_'))
                    cameras = cached_file(program, 'accepted_camera_program', lambda: read(program)).get('cameras') or []
                    if position < len(cameras):
                        camera_id = cameras[position].get('id')
                        if isinstance(camera_id, str) and camera_id:
                            possible.add(camera_id)
                            dependencies.add(program)
            else:
                labels = record.get('question_spec', {}).get('media_labels', [])
                possible = {frame['view_id'], frame.get('request_id'), Path(record['media'][index]).stem}
                if index < len(labels):
                    possible.add(labels[index])
            if record['parameters']['camera'] not in possible:
                raise NativeInputError('Depth comparison camera must identify the selected certified retained frame')
            camera = view['camera']
            entities = capture.entities()
            objects = [{'id': identifier, 'center': entities[identifier]['current_center']}
                       for identifier in (record['parameters']['A'], record['parameters']['B'])]
            replayed = _camera_depth_order({'camera': {'id': record['parameters']['camera'],
                'transform': camera['T_world_camera_usd'], 'matrix_layout': camera['matrix_layout'],
                'convention': camera['convention'], 'depth_kind': view['depth_kind']}, 'objects': objects},
                record['parameters'])
            dependencies.update(capture.dependencies)
        elif camera_depth_order:
            selected_view = next((ref for ref in record.get('media', []) if Path(ref).stem == record['parameters']['camera']), None)
            expected_camera = Path(receipt['source_directory']).resolve()/'capture'/(record['parameters']['camera'] + '.json')
            camera = derivation['inputs']['camera']
            if not isinstance(camera, dict) or set(camera) != set(CAMERA_SELECTORS):
                raise NativeInputError("inputs.camera requires individual accepted selectors for "
                                       + ", ".join(CAMERA_SELECTORS) + ". See the template's native_derivation.inputs.camera.")
            if any(not isinstance(node, dict) or set(node) != {'path','selector'} for node in camera.values()):
                raise NativeInputError("Each inputs.camera field requires {path, selector} in the public frame JSON")
            camera_nodes = camera.values()
            if not selected_view or any(accepted_path(node['path'], expected_camera.name) != expected_camera
                                        for node in camera_nodes):
                raise ValueError('Optical-depth truth must use the public image’s calibrated native observation')
            for key, selector in CAMERA_SELECTORS.items():
                if camera[key]['selector'] != selector:
                    raise NativeInputError(f"inputs.camera.{key}.selector must be {selector!r}")
            native_inputs = {'camera': resolve(camera, expected_camera.name),
                             'objects': native_object_centers(derivation['inputs']['objects'])}
            replayed = _camera_depth_order(native_inputs, record['parameters'])
        elif native_count or parameter_oracle:
            native_inputs = None
            binding_inputs = certified_center_inputs(template, record, base, receipt)
            if binding_inputs is not None:
                native_inputs = resolve(binding_inputs)
            if native_inputs is None:
                declared = derivation.get('inputs')
                try:
                    native_inputs = resolve(declared)
                except NativeInputError:
                    if not native_count or not isinstance(declared, dict) or set(declared) != {'objects'}:
                        raise
                    native_inputs = {'objects': native_object_centers(declared['objects'])}
            if native_count:
                replayed = _radius_count(native_inputs, record['parameters'])
            else:
                anchored = template['id'] in DISTANCE_PROGRAMS and {'anchor', 'objects'} <= record['parameters'].keys()
                if anchored:
                    from capabilities.dataset_authoring.fixed_native import Capture, transform

                    parameters = record['parameters']
                    targets = distance_targets(parameters)
                    if [item['id'] for item in native_inputs['objects']] != targets:
                        raise NativeInputError('Bind the exact ordered entity IDs from the measurement roles.')
                    index = camera_index(parameters['anchor'])
                    if index is not None:
                        capture = Capture(record, base, receipt)
                        view = capture.view(index, camera_only=True)
                        native_inputs['anchor'] = {'center': transform(view['camera'])[3, :3].tolist()}
                        dependencies.update(capture.dependencies)
                    elif 'anchor' in native_inputs:
                        raise NativeInputError('Conflicting separate and entity anchors. Supply one reference.')
                    if 'epsilon' in parameters:
                        native_inputs['epsilon'] = parameters['epsilon']
                if analytic_fields:
                    public_inputs = {key: record['parameters'][key] for key in analytic_fields}
                    if native_inputs != public_inputs:
                        raise NativeInputError('Resolved analytic inputs must match the public quantities')
                replayed = oracle(template['id'], native_inputs)
                if anchored:
                    replayed = public_distance_answer(replayed, record)
    except (KeyError, IndexError, TypeError, ZeroDivisionError) as error:
        raise NativeInputError(f"{template['id']} cannot replay provenance.derivation.inputs with "
                               f"record.parameters: {type(error).__name__} {error}") from error
    if derive:
        return replayed, dependencies
    if camera_depth_order and canonical_answer(template['id'], answer) == replayed:
        return dependencies
    if replayed != answer:
        if camera_depth_order and isinstance(answer, dict) and answer.get('label') not in DEPTH_LABELS:
            raise ReplayMismatch("Depth answer.label and public options must use " + ", ".join(DEPTH_LABELS))
        fields = ', '.join(replayed) if isinstance(replayed, dict) else type(replayed).__name__
        raise ReplayMismatch(f"Derived answer does not match replay from accepted native inputs for {template['id']}. "
                             f"Expected output fields: {fields}; received {type(answer).__name__}. "
                             "Save the exact oracle output in the private annotation. Round only for display.")
    return dependencies
