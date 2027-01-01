"""Select source-bound control pairs from produced question shards."""

from collections import defaultdict
from copy import deepcopy
import json
from heapq import merge
from itertools import permutations
import math
from pathlib import Path
import re

from capabilities.dataset_authoring.answer_scoring import score
from capabilities.dataset_authoring.stock_plan_variants import history_trials, plan_trials, route_trials, shortest_route_trials
from capabilities.dataset_authoring.fixed_constraints import PROGRAMS, maximum_occupancy_trials
from capabilities.dataset_authoring.fixed_programs import PUBLIC_CONTROL_TRIALS, PUBLIC_PROGRAMS
from capabilities.task_catalog.execution_support import (
    DEPTH_LABELS, NATIVE_CENTER_COUNT, PUBLIC_PROGRAM_IDS, STATIC_INSTANCE_FAMILIES, execution_template_id,
)


def valid_control_record(record, template_id):
    if not isinstance(record, dict) or record.get('template_id') != template_id:
        return False
    origin = record.get('provenance')
    return (isinstance(origin, dict)
            and all(isinstance(origin.get(key), str) and origin[key].strip() for key in ('task_id', 'path'))
            and type(origin.get('revision')) is int and origin['revision'] >= 0)


def valid_control_pair(pair, template_id):
    return (isinstance(pair, dict) and set(pair) == {'changed', 'invariant'}
            and all(valid_control_record(record, template_id) for record in pair.values()))


CONTROL_TRIALS = {**PUBLIC_CONTROL_TRIALS, 'C35-T02': maximum_occupancy_trials,
                  'C35-T03': maximum_occupancy_trials, 'C74-T03': history_trials,
                  'C71-T01': shortest_route_trials, 'C71-T02': route_trials, 'C71-T03': route_trials,
                  'P004-T02': plan_trials, 'P004-T03': plan_trials}

OBSERVATION_FIELDS = frozenset({'media', 'image', 'camera', 'frames', 'scene', 'floorplan'})


def control_identity(record):
    origin = record['provenance']
    return (origin.get('task_id'), origin.get('revision'), origin.get('derivation'),
            record.get('parameters'), record.get('media'), record.get('assets'),
            (record.get('question_spec') or {}).get('options'))


def intervention_fields(template):
    fields = tuple(dict.fromkeys(entry['name'] for entry in template['parameters']))
    if 'id' in template and 'operator_program' not in template and execution_template_id(template) == 'C11-T03':
        return tuple(dict.fromkeys((*fields, 'candidates')))
    return fields


def changed_parameters(template, original, variant):
    return {field for field in intervention_fields(template) if original.get(field) != variant.get(field)}


def public_control_inputs(original, template):
    """Project two auditable interventions from the same frozen public facts."""
    tid = execution_template_id(template)
    if tid == 'C26-T01':
        first, second = original['query']
        if first != second:
            yield 'changed', 'query', [second, first]
        yield 'invariant', 'facts', list(reversed(original['facts']))
    elif tid == ROUTE_CONTROL_TEMPLATE:
        from capabilities.dataset_authoring.fixed_constraints import route_candidate_trials

        for routes in route_candidate_trials(original):
            yield 'changed', 'routes', routes
    elif tid == 'C72-T01':
        from capabilities.dataset_authoring.history_sequence import location_log

        for time in location_log(original):
            if time != original['time']:
                yield 'changed', 'time', time
                yield 'invariant', 'time', time
        yield 'invariant', 'history', list(reversed(original['history']))
    elif tid == 'C74-T01':
        history = original['history']
        if not history:
            return
        objects = set.intersection(*(set(row) for row in history)) - {'time', original['object']}
        for target in sorted(objects):
            yield 'changed', 'object', target
        if len({row['time'] for row in history}) == len(history):
            yield 'invariant', 'history', list(reversed(history))
    elif tid in CONTROL_TRIALS and 'operator_program' not in template:
        for field, value in CONTROL_TRIALS[tid](original):
            if value == original[field]:
                continue
            # The formal scorer decides which role the trial satisfies.
            yield 'changed', field, value
            yield 'invariant', field, value


def invariant_inputs(record, template):
    """Permute an existing public choice or considered set without changing its members."""
    options = record.get('question_spec', {}).get('options', [])
    if (len(options) > 1 and all(isinstance(option, str) for option in options)
            and len(set(options)) == len(options)):
        yield 'invariant', 'option_order', list(reversed(options))
    tid = execution_template_id(template)
    parameters = record['parameters']
    if tid == 'C01-T01':
        first, second = parameters.get('A'), parameters.get('B')
        if isinstance(first, str) and isinstance(second, str) and first != second:
            yield 'invariant', 'target_order', [second, first]
    if tid in {'C04-T01', 'C04-T02'}:
        candidates = parameters.get('objects')
        if isinstance(candidates, list) and len(candidates) > 1 and all(isinstance(value, str) for value in candidates):
            if len(set(candidates)) == len(candidates):
                yield 'invariant', 'candidate_order', list(reversed(candidates))
    derivation = record['provenance'].get('derivation') or {}
    candidates = record['parameters'].get('counting_set')
    if (derivation.get('oracle') == NATIVE_CENTER_COUNT and isinstance(candidates, list) and len(candidates) > 1
            and all(isinstance(candidate, str) for candidate in candidates) and len(set(candidates)) == len(candidates)
            and isinstance((derivation.get('inputs') or {}).get('objects'), list)):
        yield 'invariant', 'counting_set_order', list(reversed(candidates))


NATIVE_CONTROL_FIELDS = {'count_radius', 'depth_tolerance', 'observer_roles', 'view_substitution', 'camera_yaw', 'calibrated_view', 'target_selector', 'roster_order'}
ROUTE_CONTROL_TEMPLATE = 'C53-T01'


def static_view_trials(record, receipt):
    """Replace one real camera while keeping the target, scene and other camera."""
    if not receipt or not receipt.get('source_directory') or len(record.get('media', ())) != 2:
        return
    from service_access.production_receipts import retained_references

    origin = record['provenance']
    if origin.get('native_episode_id') or retained_references(origin):
        return
    refs = record['question_spec'].get('observation_inputs') or ()
    if sum(ref.get('source') == 'assets' and ref.get('role') == 'target_reference' for ref in refs) != 1:
        return
    capture = Path(receipt['source_directory']) / 'capture'
    artifacts = set(receipt.get('artifacts', ()))
    approved = {name for name in artifacts
                if Path(name).parent == capture and re.fullmatch(r'view_[0-9]+[.]png', Path(name).name)
                and str(Path(name).with_suffix('.json')) in artifacts}
    media = record['media']
    if len(set(media)) != 2 or not set(media) <= approved:
        return
    for image in sorted(approved - set(media)):
        yield 'view_substitution', [media[0], image]
        yield 'view_substitution', [image, media[1]]



def calibrated_views(record):
    """Collect paired RGB and calibration references in public presentation order."""
    from service_access.production_receipts import retained_references

    origin = record['provenance']
    if origin.get('native_episode_id') or retained_references(origin) or record.get('question_assets'):
        return ()
    refs = record.get('question_spec', {}).get('observation_inputs') or ()
    if len(refs) != 4 or any(len(record.get(key, ())) != 2 for key in ('media', 'assets')):
        return ()
    for source, role in (('media', 'rgb'), ('assets', 'calibration')):
        indices = [ref.get('index') for ref in refs if ref.get('source') == source and ref.get('role') == role]
        if indices != [0, 1]:
            return ()
    if not all(Path(f).is_absolute() for f in (*record['media'], *record['assets'])):
        return ()
    return tuple(zip(record['media'], record['assets']))


def camera_pair_trials(record, pool):
    """Change exactly one calibrated observation from the same accepted capture."""
    views = calibrated_views(record)
    if not views:
        return
    for image, card in pool:
        if image not in record['media']:
            for slot in range(len(views)):
                yield 'calibrated_view', [slot, image, card]


def substitute_calibrated_view(record, template, value, receipt):
    from capabilities.dataset_authoring.camera_publication import _matches_camera_calibration, _readable_calibration
    from capabilities.dataset_authoring.fixed_native import Capture
    from capabilities.dataset_authoring.native_questions import _camera

    if (not receipt or execution_template_id(template) != 'C21-T01' or 'operator_program' in template
            or template['protocol']['interaction_required']
            or not isinstance(value, list) or len(value) != 3 or type(value[0]) is not int
            or value[0] not in (0, 1) or not all(isinstance(x, str) for x in value[1:])
            or not calibrated_views(record)):
        raise ValueError('An angle control needs a different accepted RGB and its calibration')
    slot, image, card = value
    if (not Path(image).is_absolute() or not Path(card).is_absolute() or
            Path(image).resolve() in {Path(path).resolve() for path in record['media']}):
        raise ValueError('Choose a new calibrated image in the accepted capture')
    updated = deepcopy(record)
    updated['media'][slot] = image
    updated['assets'][slot] = card
    capture = Capture(updated, Path(receipt['source_directory']), receipt)
    indices = []
    for index, (photo, file) in enumerate(zip(updated['media'], updated['assets'])):
        match = re.fullmatch(r'view_([0-9]+)[.]png', Path(photo).name)
        if not match:
            raise ValueError('Control needs a numbered native camera view')
        indices.append(int(match.group(1)))
        calibration = _readable_calibration(Path(file), capture.approved)
        if ('camera_rotation_to_world_3x3' not in calibration
                or not _matches_camera_calibration(calibration, capture.view(index)['camera'])):
            raise ValueError('Control calibration must match the selected native view')
    params, spec = _camera(capture, execution_template_id(template), None)
    params['media'] = list(updated['media'])
    refs = [{key: ref[key] for key in ('source', 'index', 'label', 'representation', 'role')}
            for ref in record['question_spec']['observation_inputs']]
    updated['parameters'] = params
    updated['question_spec'] = {**spec, 'options': [], 'parameter_bindings': params,
                                'observation_inputs': refs, 'media_labels': [ref['label'] for ref in refs
                                                                           if ref['source'] == 'media']}
    updated['provided_information'] = ['Two RGB views and the camera calibration for each view.']
    updated['provenance'] = {key: record['provenance'][key] for key in ('kind', 'task_id', 'revision', 'path')}
    updated.pop('view_indices', None)
    updated.pop('view_index', None)
    updated['provenance'].update(view_indices=indices, view_index=indices[0], second_view_index=indices[1],
                                 derivation={'schema': 'benchforge.native-derivation/v1',
                                             'oracle': record['oracle_version']})
    return updated


def selector_options(options, targets, solve):
    """Recognize a fixed name menu only when every label replays to its displayed key."""
    labels = set()
    keys = set()
    for option in options:
        if not isinstance(option, str):
            return set()
        match = re.fullmatch(r'\s*([\w-]+)\s*[:：]\s*(.+?)\s*', option)
        if not match:
            return set()
        key, label = match.groups()
        if label not in targets or label in labels or key in keys:
            return set()
        if solve(label) != {'choice_id': key}:
            return set()
        labels.add(label)
        keys.add(key)
    return labels


def selector_trials(record, template, receipt):
    """Keep observations and candidate geometry fixed, changing only a uniquely bound target."""
    from capabilities.dataset_authoring.fixed_geometry import PROGRAMS as geometry, UNIQUE_TARGET_PARAMETERS, unique_entity_targets
    from capabilities.dataset_authoring.fixed_native import Capture

    tid = execution_template_id(template)
    if not receipt or tid not in UNIQUE_TARGET_PARAMETERS:
        return
    parameter, attribute = UNIQUE_TARGET_PARAMETERS[tid]
    original = record['parameters'].get(parameter)
    spec = record['question_spec']
    stem = spec.get('stem', '')
    if not isinstance(original, str) or not original.strip():
        return
    from capabilities.dataset_authoring.fixed_geometry import marker_description, marker_stem

    generated = parameter == 'referring' and 'points' in record['parameters'] and stem == marker_stem(original)
    mention = marker_description(original) if generated else original
    if not mention or stem.count(mention) != 1:
        return
    # Change exactly one standalone mention in the query. Keep every choice fixed.
    if not re.search(r'(?<!\w)' + re.escape(mention) + r'(?!\w)', stem):
        return
    constraints = [str(spec.get(key, '')) for key in ('conditions', 'context', 'response')]
    if any(mention in text or original in text for text in constraints):
        return
    try:
        capture = Capture(record, Path(receipt['source_directory']), receipt)
        targets = unique_entity_targets(capture.entities(), attribute)
        if original not in targets:
            return
        program = geometry[tid]

        def solve(name):
            return program(capture, {**record['parameters'], parameter: name})

        options = spec.get('options') or []
        menu = None
        if any(original in str(option) for option in options):
            menu = selector_options(options, targets, solve)
            if original not in menu:
                return
        else:
            answer = solve(original)
    except (KeyError, ValueError, TypeError, OSError, ArithmeticError):
        return
    for target in targets:
        if not isinstance(target, str) or not target.strip() or target == original:
            continue
        public = marker_description(target) if generated else target
        if generated and (not public or public.casefold() == mention.casefold()):
            continue
        if any(target in text or public in text for text in constraints) or target in stem or public in stem:
            continue
        if menu is not None:
            if target in menu:
                yield 'target_selector', target
            continue
        if any(target in str(option) or public in str(option) for option in options):
            continue
        try:
            alternate = solve(target)
        except (KeyError, ValueError, TypeError, ArithmeticError):
            continue
        if alternate != answer:
            yield 'target_selector', target


def native_control_trials(record, template, receipt=None, view_pool=()):
    """Build query-only interventions that keep the accepted scene and observations."""
    if 'operator_program' in template or template['protocol']['interaction_required']:
        return
    tid = execution_template_id(template)
    parameters = record['parameters']
    yield from selector_trials(record, template, receipt)
    if STATIC_INSTANCE_FAMILIES.get(tid) == 'axial_order':
        # Reverse a public roster only when each ID has its own matching region.
        # The native solver and scorer must independently verify the effect.
        objects = parameters.get('objects')
        context = record.get('question_spec', {}).get('context')
        if (isinstance(objects, list) and isinstance(context, list) and len(objects) == len(context)
                and len(objects) >= 3 and all(isinstance(name, str) and isinstance(line, str)
                    and line.startswith(name + ' at image region ') for name, line in zip(objects, context))):
            yield 'roster_order', list(reversed(objects))
    elif tid == 'C11-T01':
        radius = parameters.get('radius')
        if type(radius) in (int, float) and math.isfinite(radius) and radius > 0:
            for factor in (.5, 2., .125, 8., .015625, 64., .95, 1.05):
                value = radius * factor
                if math.isfinite(value) and value > 0 and value != radius:
                    yield 'count_radius', value
    elif tid == 'C05-T01':
        tolerance = parameters.get('epsilon')
        if type(tolerance) in (int, float) and math.isfinite(tolerance) and tolerance >= 0:
            trials = (0., tolerance / 2, .01, .05, .25, 1., 4., 16., tolerance * 2)
            for value in dict.fromkeys(trials):
                if math.isfinite(value) and value != tolerance:
                    yield 'depth_tolerance', value
    elif tid == 'C25-T01':
        roles = ('A', 'B', 'C')
        for order in permutations(roles):
            if order != roles:
                yield 'observer_roles', list(order)
    elif tid == 'C21-T01':
        yield from camera_pair_trials(record, view_pool)
    elif tid == 'C28-T03':
        yield from static_view_trials(record, receipt)
    elif tid == 'C55-T01':
        turn = parameters.get('turn')
        if type(turn) in (int, float) and math.isfinite(turn):
            for difference in (180, 15, -15):
                yield 'camera_yaw', round((turn + difference + 180) % 360 - 180, 9)


def substitute_views(record, media):
    original = record['question_spec']
    target, = (ref for ref in original['observation_inputs']
               if ref['source'] == 'assets' and ref.get('role') == 'target_reference')
    asset = record['assets'][target['index']]
    parameters = {**record['parameters'], 'viewA': Path(media[0]).stem, 'viewB': Path(media[1]).stem}
    labels = ['View A', 'View B']
    spec = {'stem': 'In which of views A and B can you see the object in the reference image?',
            'context': ['The reference image identifies the object.'], 'conditions': ['Judge visibility from views A and B.'],
            'response': 'Return A, B, both, or neither.', 'options': ['A', 'B', 'both', 'neither'],
            'media_labels': labels, 'parameter_bindings': parameters,
            'observation_inputs': [
                *({'source': 'media', 'index': index, 'label': label, 'representation': 'image', 'role': 'rgb'}
                  for index, label in enumerate(labels)),
                {'source': 'assets', 'index': 0, 'label': 'Target reference', 'representation': 'image',
                 'role': 'target_reference'},
            ]}
    projected = {**record, 'parameters': parameters, 'media': media, 'assets': [asset], 'question_spec': spec,
                 'provided_information': ['Two views of the same scene and an image identifying the target object.']}
    for key in ('view_indices', 'view_index', 'question_assets'):
        projected.pop(key, None)
    return projected


def apply_native_control(record, field, value):
    if field == 'view_substitution':
        return substitute_views(record, value)
    original = record['question_spec']
    parameters = record['parameters'].copy()
    if field == 'roster_order':
        parameters['objects'] = value
        return {**record, 'parameters': parameters,
                'question_spec': {**original, 'context': list(reversed(original['context'])),
                                  'parameter_bindings': parameters}}
    context = ['Original question, retained here to identify the same objects and views: ' + original['stem']]
    if field == 'count_radius':
        parameters['radius'] = value
        stem = f'Using the same anchor and candidate objects, how many are at most {value} metres from the anchor center?'
        condition, response = 'Use three-dimensional center distances and include the boundary.', 'Return one integer.'
    elif field == 'depth_tolerance':
        parameters['epsilon'] = value
        smaller, larger, same = DEPTH_LABELS
        stem = ('In the same view, how does the optical-axis depth of the first target in the original '
                'comparison relate to the second target’s depth?')
        condition = (f'Use the two object centers in the original ordered comparison. '
                     f'For this question use a tolerance of {value} metres. '
                     f'Return {same} if the absolute depth difference is at most that tolerance, '
                     f'otherwise return {smaller} or {larger} for the first target relative to the second.')
        response = f'Return {smaller}, {larger}, or {same}.'
        original = {**original, 'options': list(DEPTH_LABELS)}
    elif field == 'camera_yaw':
        parameters['turn'] = value
        stem = f'After the camera turns {value} degrees from the initial view, is object A left or right of object B?'
        condition = ('A positive angle turns the camera right. Use the same ordered pair of objects and initial view '
                     'identified in the context. Apply the angle in this question.')
        response = 'Return left or right.'
    else:
        names = {'A': 'original observer position', 'B': 'original facing target', 'C': 'original object being located'}
        parameters.update({key: record['parameters'][previous] for key, previous in zip(names, value)})
        origin, facing, target = (names[key] for key in value)
        stem = f'If the observer stands at the {origin} and faces the {facing}, where is the {target}?'
        condition, response = 'Use the observer’s new facing direction.', 'Return left, right, in front, or behind.'
    return {**record, 'parameters': parameters,
            'question_spec': {**original, 'stem': stem, 'context': context, 'conditions': [condition],
                              'response': response, 'parameter_bindings': parameters}}


def projected_controls(gold, template, replay_trial=None, receipt_for=None, view_pool=()):
    """Propose only registered interventions over already accepted evidence."""
    if template.get('world_program'):
        from capabilities.dataset_authoring.world_replay import world_control_trials

        yield from world_control_trials(gold, template)
        return
    record = gold['quality_input']['record']
    tid = execution_template_id(template)
    if replay_trial is not None:
        from capabilities.dataset_authoring.fixed_geometry import UNIQUE_TARGET_PARAMETERS

        needs_receipt = tid == 'C28-T03' or tid in UNIQUE_TARGET_PARAMETERS
        receipt = receipt_for(record) if receipt_for is not None and needs_receipt else None
        for field, value in native_control_trials(record, template, receipt, view_pool):
            # The role is assigned from the independently replayed native truth.
            answer = replay_trial(gold, template, ('changed', field, value))
            if answer is not None:
                result = score(gold, answer, template)
                if result.get('format_error'):
                    continue
                role = 'invariant' if result['success'] else 'changed'
                yield role, field, value
    yield from invariant_inputs({**record, 'parameters': gold['parameters']}, template)
    if tid == 'C72-T01':
        from capabilities.dataset_authoring.history_sequence import has_position_card

        if record['provenance'].get('native_episode_id') or not has_position_card(record.get('question_spec') or {}):
            return
    if tid not in {'C26-T01', 'C72-T01', 'C74-T01', ROUTE_CONTROL_TEMPLATE, *CONTROL_TRIALS} or 'operator_program' in template:
        return
    original = gold['parameters']
    program = PUBLIC_PROGRAMS.get(tid) or PROGRAMS[tid]
    options = public_control_inputs(original, template)
    try:
        for role, field, value in options:
            if value == original[field]:
                continue
            try:
                answer = program({**original, field: value})
                result = score(gold, answer, template)
                if result.get('format_error'):
                    continue
                preserved = result['success']
            except (ValueError, KeyError, TypeError, ArithmeticError):
                continue
            if preserved == (role == 'invariant'):
                yield role, field, value
    except (ValueError, KeyError, TypeError, ArithmeticError):
        return


def apply_public_control(record, template, projection, *, receipt=None):
    """Reconstruct a selected projection without accepting supplied truth."""
    _, field, value = projection
    if field == 'calibrated_view':
        return substitute_calibrated_view(record, template, value, receipt)
    if field in NATIVE_CONTROL_FIELDS:
        if (field, value) not in native_control_trials(record, template, receipt):
            raise ValueError('Native controls must use a registered intervention over the frozen observations')
        if field == 'target_selector':
            from capabilities.dataset_authoring.fixed_geometry import UNIQUE_TARGET_PARAMETERS, marker_stem

            parameter, _ = UNIQUE_TARGET_PARAMETERS[execution_template_id(template)]
            updated = deepcopy(record)
            spec = updated['question_spec']
            original = updated['parameters'][parameter]
            if parameter == 'referring' and 'points' in updated['parameters'] and spec['stem'] == marker_stem(original):
                spec['stem'] = marker_stem(value)
            else:
                spec['stem'] = spec['stem'].replace(original, value, 1)
            updated['parameters'][parameter] = value
            spec['parameter_bindings'] = updated['parameters']
            return updated
        return apply_native_control(record, field, value)
    parameters = record['parameters']
    if any(projection == allowed for allowed in invariant_inputs(record, template)):
        updated = deepcopy(record)
        if field == 'option_order':
            updated['question_spec']['options'] = value
            return updated
        if field == 'target_order':
            updated['parameters']['A'], updated['parameters']['B'] = value
        elif field == 'candidate_order':
            updated['parameters']['objects'] = value
        else:
            updated['parameters']['counting_set'] = value
            updated['provenance']['derivation']['inputs']['objects'].reverse()
        updated['question_spec']['parameter_bindings'] = updated['parameters']
        return updated
    if not any(projection == allowed for allowed in public_control_inputs(parameters, template)):
        raise ValueError('Public control must be a registered projection of the frozen inputs')
    parameters = {**parameters, field: value}
    spec = {**record['question_spec'], 'parameter_bindings': parameters}
    tid = execution_template_id(template)
    if tid == 'C26-T01':
        first, second = parameters['query']
        facts = ', '.join(f'({lower}, {upper})' for lower, upper in parameters['facts'])
        frame = parameters.get('frame', 'fixed')
        spec.update(stem=f'In the {frame} frame, given {facts}, compare {first} relative to {second}.',
                    context=[], conditions=['Each pair is ordered from lower to higher on the same axis.'],
                    response='Return one relation label.')
        if 'order_axis' in parameters:
            from capabilities.dataset_authoring.label_domains import order_instruction

            spec['conditions'].append(order_instruction(parameters))
    elif tid == 'C72-T01':
        from capabilities.dataset_authoring.history_sequence import location_query

        spec.update(location_query(parameters))
    elif tid in ('C74-T01', 'C74-T03'):
        from capabilities.task_catalog.composed_templates import render_prompt

        spec.update(stem=render_prompt(template, parameters), context=[],
                    conditions=['Use chronological order and collapse consecutive repeats.'],
                    response=('Return the ordered sequence of container IDs.' if tid == 'C74-T01'
                              else 'Return the ordered sequence of location IDs.'))
    elif tid == ROUTE_CONTROL_TEMPLATE and field == 'routes':
        from capabilities.dataset_authoring.stock_route_variants import route_presentation

        spec.update(route_presentation(tid, parameters))
        if record.get('media'):
            spec['context'].append('The images show the baseline scene. Use the graph and routes stated here.')
        # The baseline graph attachments can contain the original candidate paths.
        # The intervention supplies its own complete public graph/grid and routes.
        if 'observation_inputs' in spec:
            spec['observation_inputs'] = [ref for ref in spec['observation_inputs'] if ref['source'] == 'media']
        record = {**record, 'assets': []}
    elif tid in ('C26-T02', 'C26-T03'):
        from capabilities.dataset_authoring.stock_order_variants import order_presentation

        spec.update(order_presentation(tid, parameters))
    elif tid in ('C08-T02', 'C08-T03', 'C10-T03', 'C18-T02'):
        from capabilities.dataset_authoring.stock_early_geometry import geometry_presentation

        spec.update(geometry_presentation(tid, parameters))
    elif tid in ('C52-T03', 'C54-T02', 'C55-T02', 'C58-T03'):
        from capabilities.dataset_authoring.stock_decision_variants import decision_presentation

        spec.update(decision_presentation(tid, parameters))
    elif tid in ('C53-T02', 'C53-T03'):
        from capabilities.dataset_authoring.stock_route_variants import route_presentation

        spec.update(route_presentation(tid, parameters))
    elif tid == 'C71-T01':
        grid = '\n'.join(' '.join(map(str, row)) for row in parameters['grid'])
        start, goal = parameters['start'], parameters['goal']
        context = ['Any attached scene view shows the baseline. Use the grid printed here.'] if record.get('media') else []
        spec.update(stem=f'Find a shortest route from {start} to {goal} on this grid:\n{grid}',
                    context=context, conditions=['Coordinates are zero-based [row, column]. Move one cell '
                                                 'up, down, left or right. Use only cells marked 0.'],
                    response='Return the path as a sequence of [row, column] cells, or null if unreachable.')
    elif tid in ('C71-T02', 'C71-T03', 'P004-T02', 'P004-T03'):
        from capabilities.task_catalog.composed_templates import render_prompt

        is_route = tid.startswith('C71-')
        conditions = (['Move one cell up, down, left or right. Cells marked 1 are blocked.']
                      if is_route else ['Each action must satisfy its preconditions, remove facts, then add facts.'])
        spec.update(stem=render_prompt(template, parameters), context=[], conditions=conditions,
                    response=('Return a path of [row,column] cells or null if infeasible.' if is_route else
                              'Return an ordered list of action objects using the action field.'))
    elif tid in ('C41-T02', 'C41-T03', 'C52-T02', 'C58-T02', 'C60-T02', 'C61-T03'):
        from capabilities.dataset_authoring.stock_finite_rules import presentation

        spec.update(presentation(tid, parameters))
    elif tid in ('C45-T02', 'C46-T01', 'C46-T03', 'C55-T03'):
        from capabilities.dataset_authoring.stock_mechanics import presentation

        spec.update(presentation(tid, parameters))
    elif tid in ('C36-T02', 'C37-T02', 'C37-T03', 'C39-T02', 'C40-T02', 'C50-T02'):
        from capabilities.dataset_authoring.stock_spatial_shapes import presentation

        spec.update(presentation(tid, parameters))
    elif tid in ('C31-T01', 'C31-T03', 'C50-T01', 'C51-T02', 'C51-T03', 'C54-T03', 'C59-T02', 'C59-T03'):
        from capabilities.dataset_authoring.stock_action_geometry import presentation

        spec.update(presentation(tid, parameters))
    elif tid in ('C34-T01', 'C34-T03', 'C36-T03', 'C38-T02', 'C38-T03', 'C39-T03', 'C40-T03', 'C42-T02', 'C42-T03'):
        from capabilities.dataset_authoring.stock_discrete_shapes import presentation

        spec.update(presentation(tid, parameters))
    elif tid in ('C45-T03',):
        from capabilities.dataset_authoring.stock_linkage import presentation

        spec.update(presentation(tid, parameters))
    elif tid in CONTROL_TRIALS:
        from capabilities.task_catalog.composed_templates import render_prompt

        context = ['Any supplied scene images show the baseline. Use the stated hypothetical quantities.']
        spec.update(stem=render_prompt(template, parameters), context=context if record.get('media') else [],
                    conditions=['For this comparison, use the quantities in the question.'],
                    response={
                        'angle': 'Return the angle in degrees.',
                        'boolean': 'Return true or false.',
                        'integer': 'Return one integer.',
                        'count_range': 'Give the minimum and maximum and indicate whether the count is unique.',
                        'integer_or_impossible': 'Return the exact step count or impossible.',
                    }[template['output_kind']])
    return {**record, 'parameters': parameters, 'question_spec': spec}


def _parameter_key(value):
    """Hash JSON values with the same equality semantics as changed_parameters."""
    if isinstance(value, dict):
        return ('object', tuple(sorted((key, _parameter_key(item)) for key, item in value.items())))
    if isinstance(value, list):
        return ('array', tuple(_parameter_key(item) for item in value))
    return value


def _ordered_candidates(*buckets):
    """Merge indices without scanning or materializing unrelated candidates."""
    previous = None
    for index in merge(*buckets):
        if index != previous:
            yield index
        previous = index


class _ControlCandidates:
    """Index the necessary parameter and source conditions of an intervention."""

    def __init__(self, candidates, template, public_program):
        self.public_program = public_program
        self.fields = intervention_fields(template)
        self.parameters = []
        self.by_parameter = defaultdict(lambda: defaultdict(list))
        self.by_options = defaultdict(lambda: defaultdict(list))
        self.by_source = defaultdict(list)
        self.by_layout = defaultdict(list)
        self.by_task = defaultdict(list)
        for index, (gold, layout, identity) in enumerate(candidates):
            values = tuple(_parameter_key(gold['parameters'].get(field)) for field in self.fields)
            self.parameters.append(values)
            if public_program:
                for position, value in enumerate(values):
                    key = (position, values[:position], values[position+1:])
                    self.by_parameter[key][value].append(index)
                options = identity[-1]
                if options:
                    self.by_options[(values, tuple(sorted(options)))][tuple(options)].append(index)
            else:
                signature = tuple(value for field, value in zip(self.fields, values)
                                  if field not in OBSERVATION_FIELDS)
                self.by_source[('layout', layout, *identity[:2])].append(index)
                self.by_source[('task', *identity[:2])].append(index)
                self.by_layout[(layout, signature)].append(index)
                self.by_task[(identity[0], signature)].append(index)

    def compatible(self, index, candidate, candidates):
        _, layout, identity = candidate
        values = self.parameters[index]
        if self.public_program:
            buckets = []
            for position, value in enumerate(values):
                key = (position, values[:position], values[position+1:])
                buckets.extend(rows for other, rows in self.by_parameter[key].items() if other != value)
            options = identity[-1]
            if options:
                buckets.extend(rows for other, rows in self.by_options[(values, tuple(sorted(options)))].items()
                               if other != tuple(options))
            yield from _ordered_candidates(*buckets)
            return
        signature = tuple(value for field, value in zip(self.fields, values)
                          if field not in OBSERVATION_FIELDS)
        yield from _ordered_candidates(self.by_source[('layout', layout, *identity[:2])],
                                       self.by_layout[(layout, signature)])
        # Preserve the original precedence: same layout first, then other
        # revisions/layouts of the same task.
        for alternative in _ordered_candidates(self.by_source[('task', *identity[:2])],
                                               self.by_task[(identity[0], signature)]):
            if candidates[alternative][1] != layout:
                yield alternative


def question_controls(questions, answers, templates, *, covered=(), projections=None, candidate_questions=(),
                      replay_trial=None, receipt_for=None, partial_targets=(), target_ids=None):
    """Use frozen items from the same template as reusable evidence."""
    local = {row['item_id'] for row in questions}
    if target_ids is not None:
        # Restrict the baseline only. The other frozen items still supply interventions.
        local.intersection_update(target_ids)
    groups = defaultdict(list)
    for question in (*questions, *candidate_questions):
        gold = answers[question['item_id']]
        template = templates.get(question['template_id'])
        group = question['template_id']
        if (not template or group in covered or 'quality_input' not in gold
                or (template['protocol']['interaction_required'] and not template.get('world_program'))
                or gold.get('retained_interaction')):
            continue
        record = gold['quality_input']['record']
        origin = record['provenance']
        layout = question.get('layout_id') or question.get('scene_group_id') or origin['task_id']
        groups[group].append((gold, layout, control_identity(record)))
    controls = {}
    for tid, candidates in groups.items():
        template = templates[tid]
        if template.get('world_program'):
            # Different recipes are never controls for one another. Replay both
            # interventions on the exact same registered source observation.
            if projections is not None:
                for gold, _, _ in candidates:
                    item = gold['item_id']
                    if item not in local:
                        continue
                    choices = {trial[0]: trial for trial in projected_controls(gold, template)}
                    if len(choices) == 2:
                        controls[item] = {}
                        projections[item] = choices
                        break
            continue
        public_program = execution_template_id(template) in PUBLIC_PROGRAM_IDS
        labels = {json.dumps(gold['answer'], sort_keys=True) for gold, _, _ in candidates}
        # Even a single answer class can supply the invariant half of a
        # pair if an independently replayed projection changes the answer.
        mixed = len(labels) > 1
        index = None
        if mixed or (projections is not None and len(candidates) > 1):
            index = _ControlCandidates(candidates, template, public_program)
        views = defaultdict(dict)
        if execution_template_id(template) == 'C21-T01' and 'operator_program' not in template:
            for candidate, _, source in candidates:
                for view in calibrated_views(candidate['quality_input']['record']):
                    views[source[:2]][view] = None
        hybrid = partial = None
        for position, (gold, layout, identity) in enumerate(candidates):
            if gold['item_id'] not in local:
                continue
            pair = {}
            for other in index.compatible(position, candidates[position], candidates) if index else ():
                variant, variant_layout, alternative = candidates[other]
                if identity == alternative:
                    continue
                changed = changed_parameters(template, gold['parameters'], variant['parameters'])
                if public_program:
                    options, alternative_options = identity[-1], alternative[-1]
                    reordered = bool(options and alternative_options and options != alternative_options
                                     and sorted(options) == sorted(alternative_options))
                    if len(changed) != 1 and (changed or not reordered):
                        continue
                else:
                    if identity[0] != alternative[0] and layout != variant_layout:
                        continue
                    if identity[:2] != alternative[:2] and changed - OBSERVATION_FIELDS:
                        continue
                    if (not changed and identity[:2] == alternative[:2]
                            and identity[3:] == alternative[3:]):
                        continue
                result = score(gold, variant['answer'], template)
                if result.get('format_error'):
                    continue
                role = 'invariant' if result['success'] else 'changed'
                if not changed and role == 'changed' and (
                        public_program or (identity[:2] == alternative[:2] and identity[4:6] == alternative[4:6])):
                    continue
                pair.setdefault(role, variant['quality_input']['record'])
                if len(pair) == 2 or not mixed:
                    break
            if len(pair) == 2:
                controls[gold['item_id']] = pair
                hybrid = partial = None
                break
            if projections is None or hybrid is not None:
                continue
            choices = {}
            for role, field, value in projected_controls(
                    gold, template, replay_trial=replay_trial, receipt_for=receipt_for,
                    view_pool=views.get(identity[:2], ())):
                if role not in pair:
                    choices.setdefault(role, (role, field, value))
                if len(pair) + len(choices) == 2:
                    hybrid = (gold['item_id'], pair, choices)
                    break
            # Preserve a usable half only on the actual fallback draw. A later
            # complete pair always takes precedence over a partial proposal.
            if gold['item_id'] in partial_targets and (pair or choices):
                partial = (gold['item_id'], pair, choices)
            if not mixed and hybrid is not None:
                break
        if hybrid or partial:
            item, pair, choices = hybrid or partial
            controls[item] = pair
            projections[item] = choices
    return controls
