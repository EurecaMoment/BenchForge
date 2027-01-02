"""Prepare evidence once for both collection and question production."""
from copy import deepcopy
import json
import math
import os
import re
from shutil import copyfileobj
from pathlib import Path
from uuid import uuid4

from capabilities import legacy_input as historic
from capabilities.dataset_authoring.evidence_dependency import ParameterError
from capabilities.task_catalog.execution_support import NATIVE_EPISODES, PUBLIC_PROGRAM_IDS, execution_template_id, native_interaction_parameters
from capabilities.task_catalog.interactive_programs import controller_id
from service_access.access_scope import current_access, workspace_path
from storage.confined_files import open_read, open_write
from storage.file_versions import file_version


def _bind_annotated_points(parameters, row):
    """Bind candidate IDs to the exact image coordinates declared with the draft."""
    provenance = row.get('provenance') or {}
    recipe = provenance.get('derivation') or {}
    inputs = recipe.get('inputs') if recipe.get('oracle') == 'c27-t01/v1' else None
    inputs = inputs if isinstance(inputs, dict) else {}
    point = parameters.get('point')
    if isinstance(point, dict) and 'pixel' in point and point.keys() <= {'pixel', 'object_id'}:
        if inputs.get('point', point['pixel']) != point['pixel']:
            raise ValueError('The public source point disagrees with the declared pixel coordinates')
        parameters['point'] = point['pixel']
    markers = parameters.get('markers')
    if isinstance(markers, list) and markers and all(isinstance(value, str) for value in markers):
        positions = inputs.get('markers')
        if not isinstance(positions, dict) or len(set(markers)) != len(markers) or set(positions) != set(markers):
            raise ValueError('Bind each declared candidate marker ID to one [column, row] position')
        parameters['markers'] = {marker: positions[marker] for marker in markers}


_METRIC_VALUE = (
    r'\s*(?P<value>[+-]?(?:\d+(?:\.\d+)?|\.\d+))\s*'
    r'(?P<unit>centimet(?:er|re)s?|cm|millimet(?:er|re)s?|mm|met(?:er|re)s?|m)\b'
)
_RADIUS_STATEMENT = re.compile(
    r'(?:\bradius(?:\s+(?:of|is))?|\bwithin|\bat\s+most|\bno\s+more\s+than|≤|<=)' + _METRIC_VALUE,
    re.IGNORECASE,
)
_AXIS_THRESHOLD = re.compile(
    r'(?:\b(?:epsilon(?:_m)?|threshold)\b\s*(?:of|is|=|:|\()?|'
    r'\bby\s+(?:more\s+than|over)|\b(?:displacement|component|offset)\s+(?:strictly\s+)?exceeds?|'
    r'\b(?:centers?|centres?)\s+(?:are\s+)?more\s+than)' + _METRIC_VALUE, re.IGNORECASE,
)


def _same_metres(declaration, bound):
    unit = declaration['unit'].lower()
    scale = .01 if unit.startswith('c') else .001 if unit.startswith(('mm', 'milli')) else 1
    return math.isclose(float(declaration['value']) * scale, bound, rel_tol=1e-12)


def _bind_axis_threshold(parameters, spec):
    """Check explicit comparison bounds without treating measured examples as thresholds."""
    relation = parameters.get('relation')
    if not isinstance(relation, dict) or 'epsilon_m' not in relation:
        return
    bound = relation['epsilon_m']
    if type(bound) not in (int, float) or not math.isfinite(bound) or bound < 0:
        raise ValueError('Specify a finite nonnegative relation.epsilon_m')

    candidates = parameters.get('candidates', ())
    identifiers = [re.escape(key) for key in candidates if isinstance(key, str) and key] if isinstance(candidates, list) else []
    disclosure = None
    if identifiers:
        disclosure = re.compile(
            r'(?<![\w.-])(?:' + '|'.join(identifiers) + r')(?![\w.-])'
            r'(?:\s*\([^()]*\))?\s+(?:(?:is|must be|should be)\s+)?'
            r'(?:qualifies|does not qualify|excluded|included|the correct answer)\b', re.I)

    def render(text):
        if not isinstance(text, str):
            return text
        if disclosure and disclosure.search(text) and '?' not in text:
            raise ValueError('State the signed threshold and candidate IDs without disclosing candidate membership.')
        text = text.replace('{epsilon_m}', str(bound))
        if any(not _same_metres(match, bound) for match in _AXIS_THRESHOLD.finditer(text)):
            raise ValueError(f'The public threshold must match relation.epsilon_m ({bound} m). '
                             'Use {epsilon_m} m for this bound. Changing the relation requires S4 evidence revision.')
        return text

    if 'stem' in spec:
        spec['stem'] = render(spec['stem'])
    for key in ('conditions', 'context'):
        if isinstance(spec.get(key), list):
            spec[key] = [render(line) for line in spec[key]]


def _bind_count_radius(parameters, spec):
    """Render the count boundary from the value replayed by the oracle."""
    radius = parameters.get('radius')
    if type(radius) not in (int, float) or not math.isfinite(radius) or radius <= 0:
        raise ValueError('Provide a positive finite parameters.radius in metres')
    if 'stem' in spec and isinstance(spec['stem'], str):
        spec['stem'] = spec['stem'].replace('{radius}', str(radius))
        lines = [spec['stem']]
    else:
        lines = []
    conditions = spec.get('conditions')
    if isinstance(conditions, list) and all(isinstance(line, str) for line in conditions):
        conditions = [line.replace('{radius}', str(radius)) for line in conditions]
        lines.extend(conditions)
        rule = f'Include each candidate whose 3D center-to-center distance is at most {radius} m.'
        if rule not in conditions:
            conditions.append(rule)
        spec['conditions'] = conditions
    for line in lines:
        for declaration in _RADIUS_STATEMENT.finditer(line):
            if not _same_metres(declaration, radius):
                raise ValueError(f'The public counting radius must match parameters.radius ({radius} m). '
                                 'Use {radius} in the stem and conditions to render the single bound value.')


def _bind_counting_population(parameters, spec):
    """Freeze the population that both the reader and the radius oracle can count."""
    anchor = parameters['anchor']
    labels = spec.get('marker_labels')
    candidates = parameters.get('counting_set')
    if candidates is None and isinstance(labels, dict) and anchor in labels:
        candidates = [identifier for identifier in labels if identifier != anchor]
    if (not isinstance(candidates, list) or not candidates
            or any(not isinstance(value, str) or not value.strip() for value in candidates)
            or anchor in candidates or len(set(candidates)) != len(candidates)):
        raise ValueError('Set parameters.counting_set to the distinct IDs of the publicly marked candidates '
                         'or bind the anchor and those candidates in question_spec.marker_labels. '
                         'A private oracle selector or an unrestricted scene description does not define the public counting set.')
    names = {identifier: identifier for identifier in [anchor, *candidates]}
    if labels is not None:
        if (not isinstance(labels, dict) or set(labels) != set(names)
                or any(not isinstance(value, str) or not value.strip() for value in labels.values())
                or len({value.casefold() for value in labels.values()}) != len(names)):
            raise ValueError('marker_labels must name the anchor and every counted candidate once, using distinct public labels')
        names = labels
    parameters['counting_set'] = sorted(candidates)
    context = spec.get('context', [])
    if isinstance(context, list):
        line = ('Anchor marker: ' + names[anchor] + '. Count only these candidate markers: '
                + ', '.join(names[identifier] for identifier in parameters['counting_set']) + '.')
        spec['context'] = context if line in context else [*context, line]


def _bind_ordered_views(parameters, media, spec):
    """Bind the reader's A/B labels to the same ordered pair the oracle consumes."""
    if len(media) != 2 or media[0] == media[1]:
        raise ValueError('Provide two distinct certified public views in A/B order')
    frames = [Path(path).stem for path in media]
    indices = [int(frame[5:]) if frame.startswith('view_') and frame[5:].isdigit() else None
               for frame in frames]
    pairs = [(('viewA', 'viewB'), [parameters.get('viewA'), parameters.get('viewB')]),
             (('view_a', 'view_b'), [parameters.get('view_a'), parameters.get('view_b')])]
    for keys, supplied in pairs:
        for index, (key, value) in enumerate(zip(keys, supplied)):
            if value is None or value == '':
                continue
            if type(value) is int and value in (index, indices[index]):
                continue
            if keys[0] == 'viewA' and isinstance(value, str):
                if value in frames and value != frames[index]:
                    raise ValueError('Public A/B bindings disagree with the certified observation order')
                continue
            raise ValueError(f'{key} must identify its matching certified view in public A/B order')
    if all(type(value) is int for value in pairs[1][1]):
        if pairs[1][1] not in ([0, 1], indices):
            raise ValueError('Public A/B indices must use one coordinate convention for the entire pair')
    for index, key in enumerate(('viewA', 'viewB')):
        if parameters.get(key) in (None, ''):
            parameters[key] = frames[index]
    conditions = spec.get('conditions', [])
    line = 'For the answer labels, A is the first view and B is the second view.'
    if isinstance(conditions, list) and line not in conditions:
        spec['conditions'] = [*conditions, line]


def _bind_route_inputs(template_id, parameters, spec):
    """Expose the given graph or route on newly authored items without disclosing a solution."""
    context = spec.get('context', [])
    if not isinstance(context, list) or not all(isinstance(line, str) for line in context):
        return
    if template_id == 'C53-T01':
        graph = parameters['map']
        if not isinstance(graph, dict) or 'obstacles' in graph or 'room_bounds_xy' in graph:
            return
        # Geometric feasibility must still be inferred from the scene. Only
        # explicitly authored adjacency belongs in this text projection.
        facts = {key: graph[key] for key in ('edges_directed', 'edges_undirected') if key in graph}
        prefix = 'Public graph (only listed passages are allowed): '
    else:
        facts = {key: parameters[key] for key in ('position', 'heading', 'route')}
        prefix = 'Given route ([x, y], +x east, +y north, numeric headings counterclockwise from east): '
    line = prefix + json.dumps(facts, ensure_ascii=False)
    spec['context'] = [entry for entry in context if not entry.startswith(prefix)] + [line]


def bind_frozen_public_query(template, parameters, spec, *, render_rule=True):
    """Reapply executable public inputs after authoring or presentation-only edits."""
    from capabilities.dataset_authoring.measurement_roles import (
        bind_public_rule, validate_parameters, validate_public_roles,
    )

    validate_parameters(template, parameters)
    validate_public_roles(template, parameters, spec)
    if render_rule:
        bind_public_rule(template, parameters, spec)
    if 'operator_program' in template:
        return
    template_id = execution_template_id(template)
    if template_id == 'C24-T03':
        _bind_axis_threshold(parameters, spec)
    elif template_id == 'C11-T03':
        from capabilities.dataset_authoring.stock_object_views import bind_view_count_population

        bind_view_count_population(parameters, spec)
    elif template_id == 'C27-T03':
        from capabilities.dataset_authoring.stock_object_views import bind_match_markers

        bind_match_markers(parameters, spec)
    elif template_id in {'C71-T01', 'C71-T02', 'C71-T03'}:
        from capabilities.dataset_authoring.stock_plan_variants import GRID_ROUTE_CONTEXT, grid_route_context

        context = spec.get('context')
        if isinstance(context, list) and all(isinstance(value, str) for value in context):
            retained_context = [value for value in context if not value.startswith(GRID_ROUTE_CONTEXT)]
            try:
                binding = grid_route_context(template_id, parameters)
            except (KeyError, TypeError) as error:
                raise ValueError(f'Provide complete public grid route parameters for {template_id}: {error}') from error
            spec['context'] = [*retained_context, binding]


def _bind_candidate_boxes(parameters):
    """Canonicalize explicit world AABBs without inferring IDs, units, geometry or option order."""
    rows = parameters.get('boxes')
    if not isinstance(rows, list) or not any(isinstance(row, dict) and 'aabb_min_m' in row for row in rows):
        return
    boxes = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'candidate_id', 'aabb_min_m', 'aabb_max_m'}:
            raise ValueError('Use a single candidate ID to [min, max] map of world AABBs in metres')
        key = row['candidate_id']
        if not isinstance(key, str) or not key.strip() or key in boxes:
            raise ValueError('World AABB candidates require distinct explicit IDs')
        bounds = [row['aabb_min_m'], row['aabb_max_m']]
        if (not all(isinstance(point, list) and len(point) == 3 and
                    all(type(v) in (int, float) and math.isfinite(v) for v in point) for point in bounds)
                or any(lo >= hi for lo, hi in zip(*bounds))):
            raise ValueError('Each world AABB needs finite, increasing [min, max] XYZ coordinates in metres')
        boxes[key] = bounds
    parameters['boxes'] = boxes


def public_bindings(template, row):
    """Resolve a misplaced stock parameter map only when its meaning is unique."""
    spec = row.get('question_spec')
    bindings = spec.get('parameter_bindings', {}) if isinstance(spec, dict) else {}
    if not isinstance(bindings, dict):
        raise ValueError('question_spec.parameter_bindings must be an object')
    if 'parameter_bindings' not in row:
        return bindings
    alias = row['parameter_bindings']
    if not isinstance(alias, dict):
        raise ValueError('parameter_bindings must be an object')
    declared = {entry['name'] for entry in template['parameters']}
    if 'operator_program' in template or alias.keys() - declared:
        raise ValueError('Use parameters and question_spec.parameter_bindings for the registered template. '
                         'Only declared stock parameters may be supplied in top-level parameter_bindings.')
    # JSON true and 1 compare equal in Python but denote different operands.
    encoded = {key: json.dumps(value, sort_keys=True) for key, value in alias.items()}
    if isinstance(spec, dict) and 'parameter_bindings' in spec:
        if encoded != {key: json.dumps(value, sort_keys=True) for key, value in bindings.items()}:
            raise ValueError('Conflicting parameter_bindings and question_spec.parameter_bindings. '
                             'Submit one consistent parameter map in question_spec.parameter_bindings.')
    parameters = row.get('parameters')
    if isinstance(parameters, dict):
        for key in sorted(alias.keys() & parameters.keys()):
            if encoded[key] != json.dumps(parameters[key], sort_keys=True):
                raise ParameterError(key, 'Conflicting public parameter bindings. Use the same value in parameters '
                                     'and question_spec.parameter_bindings.')
    return alias


def prepare_parameters(template, row, *, authored_options=False):
    if 'provenance' in row:
        from capabilities.dataset_authoring.source_binding import checked_derivation

        checked_derivation(row['provenance'])
    parameters = row.get('parameters', {})
    spec = row.get('question_spec')
    if not isinstance(parameters, dict) or not isinstance(spec, dict):
        raise ValueError('A parameters object and a question_spec object are required')
    from capabilities.dataset_authoring.stock_depth import (
        METRE_CHOICE_TEMPLATES, PIXEL_DEPTH_TEMPLATES, bind_pixel_depth_question,
        normalize_metre_options, render_metre_options,
    )

    metric_choice = (authored_options and 'operator_program' not in template
                     and execution_template_id(template) in METRE_CHOICE_TEMPLATES)
    if authored_options and not metric_choice:
        from capabilities.dataset_authoring.question_writing import bind_ordered_response, normalize_authored_options

        ordered_ids = template.get('output_kind') == 'ordered_ids'
        normalize_authored_options(spec, ordered_ids=ordered_ids)
        if ordered_ids and 'sequence' in template.get('output_schema', {}):
            bind_ordered_response(spec)
    bindings = public_bindings(template, row)
    original_parameters, original_bindings = parameters, bindings
    if metric_choice:
        if 'options' in parameters:
            parameters = {**parameters, 'options': normalize_metre_options(parameters['options'])}
        if 'options' in bindings:
            bindings = {**bindings, 'options': normalize_metre_options(bindings['options'])}
    if authored_options and execution_template_id(template) == 'C13-T02' and 'operator_program' not in template:
        from capabilities.dataset_authoring.fixed_geometry import world_left_frame

        if 'frame' in parameters:
            parameters = {**parameters, 'frame': world_left_frame(parameters['frame'])}
        if 'frame' in bindings:
            bindings = {**bindings, 'frame': world_left_frame(bindings['frame'])}
    conflicts = sorted(key for key in parameters.keys() & bindings.keys()
                       if json.dumps(parameters[key], sort_keys=True) != json.dumps(bindings[key], sort_keys=True))
    if conflicts:
        raise ParameterError(conflicts[0], 'Conflicting public parameter bindings: ' + ', '.join(conflicts)
                             + '. Bind the same values in parameters and question_spec.parameter_bindings.')
    merged = {**bindings, **parameters}
    base_id = controller_id(template)
    retained = row.get('retained_interaction')
    if isinstance(retained, dict) and retained.get('schema') == 'benchforge.retained-interaction/v2':
        from capabilities.dataset_authoring.retained_interaction import public_contract, validate_declaration

        declaration = validate_declaration(retained)
        contract = public_contract(declaration)
        actions = [action['action'] for action in contract['actions']]
        frozen = {'action_spec': ', '.join(actions),
                  'budget': contract['max_actions']}
        # Preserve the exact spelling of a previously frozen action list.
        if merged.get('action_spec') == historic.list_separator.join(actions):
            frozen['action_spec'] = merged['action_spec']
        if any(key in merged and merged[key] != value for key, value in frozen.items()):
            raise ValueError('Public action specification and budget must match the frozen retained controller')
        merged.update(frozen)
    elif base_id in NATIVE_EPISODES:
        frozen = native_interaction_parameters(base_id)
        mismatch = [key for key in frozen.keys() & merged.keys() if merged[key] != frozen[key]]
        if mismatch:
            raise ValueError('Use the registered manipulation scene and control interface: ' + ', '.join(sorted(mismatch)))
        merged = {**frozen, **merged}
    from capabilities.dataset_authoring.question_writing import bound_media_labels

    media_count = len(row.get('media') or [])
    labels = bound_media_labels(spec, media_count)
    if (authored_options and execution_template_id(template) == 'C28-T03'
            and 'operator_program' not in template):
        _bind_ordered_views(merged, row.get('media') or [], spec)
    required = [item['name'] for item in template['parameters']]
    missing = []
    for key in required:
        if key in merged and merged[key] is not None and merged[key] != '':
            continue
        if 'operator_program' in template:
            missing.append(key)
            continue
        aliases = {'object': ('target_label',), 'P': ('marker_id',),
                   'unit': ('requested_unit',), 'objects': ('candidates',), 'points': ('markers',)}
        candidates = [merged[name] for name in (key + '_label', *aliases.get(key, ()))
                      if name in merged and merged[name] is not None and merged[name] != '']
        if candidates and all(value == candidates[0] for value in candidates):
            merged[key] = candidates[0]
        elif key in ('media', 'image') and isinstance(labels, list) and labels and len(labels) == media_count and all(isinstance(label, str) and label.strip() for label in labels):
            merged[key] = ', '.join(labels)
        else:
            missing.append(key)
    if missing:
        raise ParameterError(missing[0], template['id'] + ' has unresolved public parameters: '
                             + ', '.join(missing) + '. Bind these fields in parameters and '
                             'question_spec.parameter_bindings on the accepted observation.')
    if execution_template_id(template) == 'C27-T01' and 'operator_program' not in template:
        _bind_annotated_points(merged, row)
    if authored_options and 'operator_program' not in template:
        template_id = execution_template_id(template)
        if template_id in ('C47-T02', 'C47-T03'):
            from capabilities.dataset_authoring.stock_support_removal import bind_runtime

            bind_runtime(template_id, merged)
        if template_id in {'C12-T01', 'C13-T01', 'C13-T02', 'C13-T03'}:
            _bind_candidate_boxes(merged)
        if (template_id == 'C72-T01' and row.get('derive_answer') is True
                and not (row.get('provenance') or {}).get('native_episode_id')):
            from capabilities.dataset_authoring.history_sequence import bind_location_query

            bind_location_query(merged, spec)
        elif template_id == 'C11-T01':
            _bind_counting_population(merged, spec)
            _bind_count_radius(merged, spec)
        elif template_id in ('C53-T01', 'C53-T03'):
            _bind_route_inputs(template_id, merged, spec)
        elif template_id == 'C68-T01' and spec.get('options') and 'candidates' not in merged:
            # Only a new authoring pass may choose a roster. A later wording
            # repair must retain it, even if an unselected ID was a distractor.
            from capabilities.dataset_authoring.measurement_roles import public_candidate_id

            options = spec['options']
            if not isinstance(options, list):
                raise ParameterError('candidates', 'List each public option as ID: label.')
            merged['candidates'] = sorted(public_candidate_id(option) for option in options)
        elif template_id == 'C24-T03':
            from capabilities.dataset_authoring.stock_calibrated_views import bind_axis_candidates

            bind_axis_candidates(merged, spec)
    template_id = execution_template_id(template)
    if template_id in PIXEL_DEPTH_TEMPLATES and 'operator_program' not in template:
        spec = bind_pixel_depth_question(template_id, merged, spec, media_count)
        row['question_spec'] = spec
        if 'provided_information' in row:
            row['provided_information'] = ['depth_map', 'Question lists the zero-based coordinates and IDs of every query pixel.']
    bind_frozen_public_query(template, merged, spec, render_rule=authored_options)
    if template_id == 'C28-T01' and 'operator_program' not in template and row.get('provided_information'):
        from capabilities.dataset_authoring.visibility_publication import validate_visibility_claims

        validate_visibility_claims(merged, spec, provided=row['provided_information'])
    changed = sorted(k for k in merged if k not in original_parameters or merged[k] != original_parameters[k])
    if original_bindings != merged or 'parameter_bindings' not in spec:
        changed.append('question_spec.parameter_bindings')
    if metric_choice:
        choice_text = render_metre_options(merged['options'], spec.get('options'))
        if choice_text != spec.get('options'):
            spec['options'] = choice_text
            changed.append('question_spec.options')
    row['parameters'] = merged
    spec['parameter_bindings'] = dict(merged)
    if 'parameter_bindings' in row:
        row.pop('parameter_bindings')
        changed.append('parameter_bindings')
    return changed


def navigation_instance(record):
    """Separate the certified decision problem from the execution that recorded it."""
    origin = record.get('provenance') or {}
    derivation = origin.get('derivation') or {}
    if not isinstance(derivation, dict):
        return None
    # Image and memory goals wrap a category reference. The earlier visit
    # stays in its proof, and is never counted as a second current problem.
    goal = derivation.get('native_goal')
    reference = derivation.get('reference') if goal else None
    route = reference.get('derivation', {}) if isinstance(reference, dict) else derivation
    grid = route.get('native_navigation') if isinstance(route, dict) else None
    if (not isinstance(grid, dict) or grid.get('schema') != 'benchforge.certified-scene-navigation/v1'
            or not {'actor_path', 'category', 'origin_world_xy_m'} <= grid.keys()
            or 'actions' not in route or not {'task_id', 'revision'} <= origin.keys()):
        return None
    params = record.get('parameters') or {}
    target = goal['grid']['goals'] if goal else grid['category']
    return {
        'template_id': record['template_id'], 'task_id': origin['task_id'], 'revision': origin['revision'],
        'body_path': grid['actor_path'], 'origin': grid['origin_world_xy_m'], 'target': target,
        'history': params.get('history_cue'), 'turn': derivation.get('turn', 0),
        'actions': route['actions'],
    }


def record_identity(template, row, base, presentation=None):
    """A scene/parameter/observation binding identifies a distinct task instance."""
    from service_access.production_receipts import retained_references

    provenance = row['provenance']
    refs = retained_references(provenance)
    observations = []
    for index, value in enumerate(row.get('media', [])):
        ref = refs[index] if refs else None
        observations.append(ref or str((Path(base) / value).resolve()))
    observation_identity = [provenance.get('task_id'), provenance.get('revision'), observations]
    navigation = navigation_instance(row) if template['protocol']['interaction_required'] else None
    if navigation:
        observation_identity = navigation
    elif template['protocol']['interaction_required']:
        derivation = provenance.get('derivation') or {}
        observation_identity.extend([provenance.get('native_episode_id'),
                                     derivation.get('seed'), derivation.get('turn')])
    elif (provenance.get('native_episode_id') and any(
            role.get('kind') in {'imu', 'contacts', 'rgbd'}
            for role in (template.get('evidence_roles') or {}).values())):
        # Two different registered carrier measurements remain different
        # observations even when both questions have no public RGB frames.
        # A rewording or copy of the same episode still has the same identity.
        observation_identity.append(provenance['native_episode_id'])
    elif (execution_template_id(template) in PUBLIC_PROGRAM_IDS
          or not observations and not row.get('assets')):
        observation_identity = []
    parameters = None if navigation else row['parameters']
    identity = json.dumps([template['id'], parameters, observation_identity],
                          sort_keys=True, ensure_ascii=False, allow_nan=False)
    # Identical question text and physical evidence are also duplicates even
    # when an answer source introduces irrelevant private parameters.
    public = None
    if presentation is not None:
        from capabilities.dataset_authoring.question_writing import question_text
        public = json.dumps([template['id'], question_text(presentation), observation_identity,
                             [str((Path(base) / value).resolve()) for value in row.get('assets', [])]],
                            sort_keys=True, ensure_ascii=False, allow_nan=False)
    return identity, public


def _interactive_writing_feedback(template, row):
    """Include related authoring requirements when the same draft must be revised."""
    from capabilities.dataset_authoring.assessment_input_contracts import contract_for_template

    notes = []
    if template['protocol'].get('history_access_required') and not row.get('history_access_mode'):
        notes.append('Set top-level history_access_mode on every affected JSONL row. '
                     'Use previous_observations when the contract provides prior public views')
    contract = contract_for_template(controller_id(template))
    if contract:
        notes.append('Allowed observation_inputs roles: ' + ', '.join(contract['allowed_roles']))
    notes.append('Use options=[] for free actions and request one action per observation')
    return '. '.join(notes)


def candidate_identity(template, row, base):
    """Compute the formal identity before replay or attachment creation.

    Preparation runs on a copy so generators can screen planned attachment paths
    without changing their candidate. Only identities of certified rows should
    occupy a shared admission set.
    """
    from capabilities.dataset_authoring.question_writing import validate_spec

    candidate = deepcopy(row)
    prepare_parameters(template, candidate)
    try:
        presentation = validate_spec(candidate.get('question_spec'), candidate['parameters'],
                                     len(candidate.get('media', [])), candidate.get('assets', []))
        protocol = template.get('protocol') or {}
        if (protocol.get('interaction_required') and protocol.get('history_access_required')
                and row.get('derive_answer') is True and not row.get('history_access_mode')):
            raise ValueError('History template needs a frozen history access mode')
    except ValueError as error:
        if (template.get('protocol') or {}).get('interaction_required') and row.get('derive_answer') is True:
            raise ValueError(f'{error}. {_interactive_writing_feedback(template, row)}') from error
        raise
    return record_identity(template, candidate, base, presentation)


def _absolute_references(node, base):
    if isinstance(node, list):
        for child in node:
            _absolute_references(child, base)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key in ('path', 'frame_source_archive', 'zip_path') and isinstance(value, str):
                node[key] = str((base / value).resolve())
            else:
                _absolute_references(value, base)


def resolve_question_attachment(name, base, workspace):
    """Resolve task assets and published media without shadowing a ledger-relative file."""
    path = Path(name)
    if path.is_absolute() or '..' in path.parts or (base / path).exists():
        return name
    public = (path.parts[:1] == ('operations',) and 'steps' in path.parts
              and any(parent.name in ('assets', 'media') and parent.parent.name in ('dataset', 'repaired-dataset')
                      for parent in path.parents))
    if not public and path.parts[:1] != ('tasks',):
        return name
    candidate = workspace / path
    if not candidate.is_file() or candidate.resolve() != candidate or not candidate.is_relative_to(workspace):
        return name
    return str(workspace_path(candidate) if current_access() else candidate)


def snapshot_question_assets(record, base, receipt, workspace, revision, copies):
    """Bind workspace attachments to one S4 revision, preserving bundle paths and indices."""
    paths = record.get('assets', [])
    if not paths:
        return
    workspace = workspace.resolve()
    certified = set(receipt.get('artifacts', ()))
    episode = record['provenance'].get('native_episode_id')
    for source in receipt.get('native_episodes', ()):
        if episode and source['id'] == episode:
            certified.update(path for sensor in source.get('public_sensors', ()) for path in sensor['assets'])
            break
    authored = [base / path for path in paths]
    resolved = [path.resolve() for path in authored]
    local = {path: original for path, original in zip(resolved, authored)
             if path.is_relative_to(workspace) and str(path) not in certified}
    if not any(not path.is_relative_to(workspace / '.benchforge-collections') for path in local):
        return

    # Preserve the whole local attachment layout, including declared JSON dependencies.
    from capabilities.dataset_authoring.public_assets import validate_public_assets

    versions = {path: file_version(path) for path in local}
    validate_public_assets(resolved, base / record['provenance']['path'])
    for path, authored_path in local.items():
        original = versions[path]
        if current_access():
            workspace_path(authored_path)
        target = revision / 'public-assets' / path.relative_to(workspace)
        if path in copies:
            if copies[path] != original:
                raise ValueError('Question attachment changed during S4: ' + path.name)
            continue
        if os.name == 'posix':
            with open_read(workspace, path) as source, open_write(workspace, target) as output:
                before = os.fstat(source.fileno())
                copyfileobj(source, output, length=1024 * 1024)
                after = os.fstat(source.fileno())
                if (any([stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]
                        != original for stat in (before, after)) or file_version(path) != original):
                    raise ValueError('Question attachment changed during S4: ' + path.name)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            with path.open('rb') as source, target.open('xb') as output:
                copyfileobj(source, output, length=1024 * 1024)
            if file_version(path) != original:
                raise ValueError('Question attachment changed during S4: ' + path.name)
        copies[path] = original
    record['assets'] = [str(revision / 'public-assets' / path.relative_to(workspace)) if path in local else value
                        for value, path in zip(paths, resolved)]


def freeze_collection(workspace, source, records, answers, versions):
    """Publish a ledger last, pointing only at validated data and version-specific answers."""
    workspace = Path(workspace).resolve()
    access = current_access()
    if access and Path(access.root_path).resolve() != workspace:
        raise PermissionError('Collection revisions require the active conversation workspace')
    revision = workspace / '.benchforge-collections' / uuid4().hex
    def save(path, content):
        if os.name == 'posix':
            with open_write(workspace, path) as stream:
                stream.write(content.encode('utf-8'))
        else:
            path.parent.mkdir(exist_ok=True, parents=True)
            with path.open('x', encoding='utf-8', newline='\n') as stream:
                stream.write(content)

    result_versions = dict(versions)
    copies = {}
    ledger = revision / 'evidence.jsonl'

    def write_records(stream):
        for original, answer_path in records:
            row = deepcopy(original)
            for key in ('media', 'assets'):
                if key in row:
                    row[key] = [str((source.parent / name).resolve()) for name in row[key]]
            _absolute_references(row['provenance'], source.parent)
            if answer_path in answers:
                if answer_path not in copies:
                    copy = revision / 'answers' / f'{len(copies):08d}.json'
                    save(copy, json.dumps(answers[answer_path], ensure_ascii=False))
                    info = copy.stat()
                    result_versions[str(copy)] = [info.st_size, info.st_mtime_ns]
                    copies[answer_path] = copy
                row['provenance']['path'] = str(copies[answer_path])
            stream.write((json.dumps(row, ensure_ascii=False) + '\n').encode('utf-8'))

    if os.name == 'posix':
        with open_write(workspace, ledger) as stream:
            write_records(stream)
    else:
        ledger.parent.mkdir(exist_ok=True, parents=True)
        with ledger.open('xb') as stream:
            write_records(stream)
    return ledger, result_versions


def _route(episode, cache):
    path = episode.get('path') if episode else None
    if not path:
        raise ValueError('Independent motion requires a registered native trajectory receipt')
    if path not in cache:
        samples = json.loads(Path(path).read_bytes())['frames']
        matrices = [sample['frame']['camera_world'] for sample in samples]
        points = [tuple(float(row[3]) for row in matrix[:3]) for matrix in matrices]
        # Intermediate samples on the same leg and changes to the sampling
        # clock share the same physical source.
        stack = []
        for point in points:
            if stack and math.dist(stack[-1], point) < 0.02:
                continue
            while len(stack) >= 2:
                a, b = stack[-2:]
                ab, bc = math.dist(a, b), math.dist(b, point)
                if ab + bc - math.dist(a, point) > 0.02:
                    break
                stack.pop()
            stack.append(point)
        orientations = [tuple(round(float(row[2]), 1) for row in matrix[:3]) for matrix in matrices]
        if not stack or (len(stack) < 2 and len(set(orientations)) < 2):
            raise ValueError('Independent motion requires a measured change in camera pose')
        cache[path] = ([tuple(round(axis, 1) for axis in point) for point in stack],
                       orientations[0], orientations[-1])
    return cache[path]


def _public_viewpoints(receipt, record, base, cache):
    """Count certified camera poses rather than render jobs or renamed media."""
    from service_access.production_receipts import inventory_paths, retained_references

    refs = retained_references(record['provenance'])
    certified = {(row['batch_id'], row['job_id'], row['view_id']): row['frame']
                 for row in receipt.get('retained_frames', [])}
    viewpoints = set()
    for index, media in enumerate(record.get('media', [])):
        ref = refs[index] if refs else None
        if ref:
            frame = certified.get((ref['batch_id'], ref['job_id'], ref['view_id']), {})
            matrix = frame.get('camera_world')
        else:
            metadata = (Path(base) / media).resolve().with_suffix('.json')
            if metadata not in inventory_paths(receipt):
                continue
            key = ('view_calibration', str(metadata))
            if key not in cache:
                document = json.loads(metadata.read_bytes())
                camera = document.get('camera', {})
                saved = camera.get('T_world_camera_usd')
                cache[key] = list(zip(*saved)) if saved and camera.get('matrix_layout') == 'usd_row_vectors' else None
            matrix = cache[key]
        if (isinstance(matrix, (list, tuple)) and len(matrix) == 4
                and all(isinstance(row, (list, tuple)) and len(row) == 4 for row in matrix)
                and all(type(value) in (int, float) and math.isfinite(value)
                        for row in matrix for value in row)):
            viewpoints.add(tuple(round(value, 4) for row in matrix[:3] for value in row))
    return viewpoints


def _body_motion(episode, cache):
    path = episode.get('path') if episode else None
    if not path:
        raise ValueError('Independent body motion requires a registered native trajectory')
    key = ('body_motion', path)
    if key not in cache:
        native = json.loads(Path(path).read_bytes())
        samples = native.get('trajectory', [])
        if len(samples) < 2:
            raise ValueError('Independent body motion requires measured initial and final state')
        baseline, final = ({body['prim_path']: body for body in row['bodies']}
                           for row in (samples[0], samples[-1]))
        event = (native.get('event') or {}).get('contract', {})
        target = event.get('subject_path') or native.get('motion_subject')
        keys = ({target} if target else baseline.keys() & final.keys()) & baseline.keys() & final.keys()
        def pose(body):
            q = body['orientation_xyzw']
            sign = -1 if next((v for v in reversed(q) if abs(v) > 1e-8), 0) < 0 else 1
            return [round(v, 3) for v in body['position_world_m']] + [round(v * sign, 3) for v in q]
        changed = []
        for body in sorted(keys):
            first, last = pose(baseline[body]), pose(final[body])
            if any(pose(state) != first for sample in samples[1:] for state in sample['bodies']
                   if state['prim_path'] == body):
                changed.append([body.rsplit('/', 1)[-1], first, last])
        if not changed:
            raise ValueError('Independent body motion requires measured motion of the native target')
        cache[key] = [changed, event.get('kind')]
    return cache[key]


def certified_instance(receipt, record, episode, *, trajectory, interactive, cache, base,
                       motion_source='camera', observation_identity=False):
    """Count state changes for static items and use conservative motion lineage."""
    from capabilities.scene_authoring.contracts.layout_identity import receipt_layout

    layout = receipt_layout(receipt)
    # Keep re-registrations, resampling and alternate windows of the same
    # physical source together. Only service-certified equivalence keys split it.
    route = (_body_motion(episode, cache) if motion_source == 'body' else _route(episode, cache)
             ) if trajectory and episode and episode.get('path') and not interactive else None
    viewpoints = _public_viewpoints(receipt, record, base, cache)
    if interactive:
        key = ['decision', layout, (episode or {}).get('decision_instance_key') or 'baseline']
    elif trajectory:
        key = ['motion', layout, route if route else 'baseline']
    else:
        key = ['state', layout, receipt.get('state_fingerprint') or 'baseline']
    if observation_identity and not interactive and not trajectory and len(viewpoints) > 1:
        # Real calibrated poses and the actual frozen state, independent of file names or order.
        # Quantize camera poses so sub-millimetre jitter cannot generate new sources.
        calibrated = sorted({tuple(round(value, 2) for value in pose) for pose in viewpoints})
        if len(calibrated) > 1:
            key += ['observation', calibrated]
    conditions = []
    if len(viewpoints) > 1:
        conditions.append('multi_view')
    if route:
        conditions.append('native_motion')
    if interactive and episode:
        conditions.append('interactive')
    return {'layout': layout, 'instance': json.dumps(key, sort_keys=True, separators=(',', ':')),
            'conditions': conditions}
