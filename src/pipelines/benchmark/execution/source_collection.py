"""S3 observation certification independent of formal question authoring."""
from collections import Counter, defaultdict
from itertools import chain
from pathlib import Path
import json
import re
from urllib.error import HTTPError

from capabilities.dataset_authoring.collection_recovery import (
    certified_instance, freeze_collection, navigation_instance, public_bindings,
)
from capabilities.dataset_authoring.evidence_dependency import (
    EvidenceDependencyError, ParameterError, PublicInputGap, evidence_finding,
)
from capabilities.dataset_authoring.observation_inputs import sensor_channels
from capabilities.dataset_authoring.public_sensors import MOUNT_CONTRACT
from capabilities.dataset_authoring.production import (
    validate_observation_sensor_assets, validate_public_assets, validate_public_media,
)
from capabilities.dataset_authoring.question_group_receipts import (
    in_question_group_scope, missing_question_group_members, validate_question_group_member,
)
from capabilities.dataset_authoring.source_binding import (
    derive_source_answer, observation_sources, prepare_certified_answer,
)
from capabilities.dataset_authoring.trajectory_evidence import validate_native_episode
from capabilities.dataset_authoring.stock_object_views import (
    NATIVE_SEMANTIC_USD, SEMANTIC_ATTRIBUTES, SEMANTIC_PART_TEMPLATES, SEMANTIC_REQUIREMENTS,
    PROGRAMS as OBJECT_PROGRAMS, QUERY_CHECKS,
    semantic_part_targets,
)
from capabilities.dataset_authoring.stock_visibility_variants import CONTAINER_PROGRAMS, require_container_source
from capabilities.scene_authoring.contracts.layout_identity import receipt_layout
from capabilities.scene_library.source_policy import check_source
from capabilities.task_catalog.allocation import (
    counts_for, coverage_ready, instance_progress, instance_quotas, match_instances,
)
from capabilities.task_catalog.benchmark import all_templates
from capabilities.task_catalog.execution_support import episode_requirements
from capabilities.task_catalog.observation_contracts import minimum_public_views
from capabilities.dataset_authoring.evidence_contract import MissingObservation, static_view_indices
from capabilities.dataset_authoring.ledger_input import ledger_text
from pipelines.benchmark.execution.camera_pairs import (
    CAMERA_TEMPLATES, additional_pairs, body_frame_claim, camera_pair_claim, resolve_pair_media, unique_camera_tracks,
)
from pipelines.benchmark.execution.capture_index import capture_observation, collection_capture_origin, frame_keys
from pipelines.benchmark.execution.measurement_feasibility import (
    evidence_id, measurement_feasibility, measurement_requirements, measurement_summary, probe_measurement_source,
    requires_source_change,
)
from service_access.access_scope import current_access, workspace_path
from service_access.production_receipts import SceneReceipts, production_fields, retained_references
from storage.file_versions import file_version, matches_version


OBSERVATION_COLLECTION = 'benchforge.observation-collection/v1'

def _require_certified_public_views(record, template, base):
    """Check author-visible physical views after their source identities are verified."""
    required_views = minimum_public_views(template)
    if required_views > 1:
        media = record.get('media') or ()
        frames = frame_keys(record.get('provenance') or {})
        identities = {((frames[index] if index < len(frames) else None) or Path(base, name).resolve())
                      for index, name in enumerate(media)}
        if len(identities) < required_views:
            raise EvidenceDependencyError(
                f'This item requires {required_views} distinct certified public views, '
                f'but this evidence row provides {len(identities)}. '
                'Bind the views together using ordered view_indices or retained_frames '
                'from the accepted capture, or select a compatible measurement.',
                'public_view_binding', required=required_views, available=len(identities))


def _check_visible_targets(capture, record, targets):
    """A scene-level witness must also be usable in the public observation."""
    from capabilities.dataset_authoring.native_primitives import visible_targets

    available = visible_targets(capture, targets, [0])
    parameters = record.get('parameters')
    declared = [record.get('object_id')]
    if isinstance(parameters, dict):
        declared.extend([parameters.get('object'), parameters.get('object_id')])
    chosen = [value for value in declared if value is not None]
    if any(value not in available or value != chosen[0] for value in chosen):
        raise ParameterError('object', 'Bind one visible native target consistently in object_id and '
                             'parameters.object. Available source IDs in this view: ' + ', '.join(available[:6]),
                             candidates=available[:6])
    return available


def _capture(record, base, receipt):
    from capabilities.dataset_authoring.fixed_native import Capture

    return Capture(record, base, receipt)


def _preflight_declared_query(record, template, base, receipt, *, admission=None):
    """Check complete requests for deterministic truth before spending on question writing."""
    from capabilities.task_catalog.execution_support import STATIC_INSTANCE_FAMILIES, execution_template_id
    from capabilities.dataset_authoring.measurement_roles import validate_parameters

    base_id = execution_template_id(template)
    operands = record.get('parameters', record.get('params'))
    try:
        if (base_id == 'C27-T01' and 'operator_program' not in template
                and not template.get('world_program') and isinstance(operands, dict)):
            from capabilities.dataset_authoring.collection_recovery import _bind_annotated_points
            from capabilities.dataset_authoring.source_binding import checked_derivation

            checked_derivation(record.get('provenance') or {})
            operands = dict(operands)
            _bind_annotated_points(operands, record)
            record = {**record, 'parameters': operands}
        validate_parameters(template, operands)
    except ParameterError as error:
        if admission is None or record.get('derive_answer') is True or (record.get('provenance') or {}).get('derivation'):
            raise
        admission['query_revision'] = {'field': error.field, 'next': str(error)[:512]}
        return probe_measurement_source({**record, 'parameters': {}}, template, base, receipt, admission)
    dependencies = probe_measurement_source(record, template, base, receipt, admission)

    family = STATIC_INSTANCE_FAMILIES.get(template['id'])
    if (family and not record.get('parameters') and len(record.get('media', ())) == 1
            and receipt.get('source_directory') and not record['provenance'].get('native_episode_id')
            and 'operator_program' not in template):
        from capabilities.dataset_authoring.spatial_bindings import static_instance

        capture = _capture(record, base, receipt)
        static_instance(capture, family)
        dependencies.update(capture.dependencies)
    if execution_template_id(template) == 'C53-T02' and 'operator_program' not in template:
        parameters = record.get('parameters')
        if isinstance(parameters, dict) and {'map', 'costs', 'routes', 'start', 'goal'} <= parameters.keys():
            from capabilities.dataset_authoring.stock_route_variants import require_weighted_route_comparison

            require_weighted_route_comparison(parameters)
    if template['id'] == 'C01-T02':
        from capabilities.dataset_authoring.native_primitives import surface_capture, verify_surface_domain

        if (capture := surface_capture(record, base, receipt)) is not None:
            parameters = record.get('parameters') or {}
            boxes = verify_surface_domain(capture, parameters)
            dependencies.update(capture.dependencies)
            if len(boxes) < 2:
                return dependencies
    if template['id'] == 'C07-T01' and receipt.get('source_directory'):
        from capabilities.dataset_authoring.native_axis import certified_extent_sources

        evidence, geometry = certified_extent_sources(receipt)
        if geometry is None:
            raise ValueError('This query needs a scene revision with service-certified flattened geometry. '
                             'Select a compatible revision or capture the missing geometry on an authorized scene.')
        dependencies.update((evidence, geometry))
    from capabilities.task_catalog.execution_support import BODY_TRACK_MINIMUM

    if (base_id in BODY_TRACK_MINIMUM and 'operator_program' not in template
            and record['provenance'].get('native_episode_id')):
        from capabilities.dataset_authoring.fixed_temporal import Trajectory, require_body_tracks

        episode = Trajectory(record, receipt)
        require_body_tracks(episode.public(), BODY_TRACK_MINIMUM[base_id])
        dependencies.add(episode.path)
    if (base_id in ('C15-T01', 'C15-T02', 'C15-T03') and 'operator_program' not in template
            and len(record.get('media', ())) == 2 and record['provenance'].get('native_episode_id')):
        from capabilities.dataset_authoring.fixed_temporal import (
            Trajectory, camera_motion, camera_turn_label, combined_camera_components,
        )

        # A two-frame observation fixes the segment even before choices are authored.
        episode = Trajectory(record, receipt)
        if base_id == 'C15-T03':
            combined_camera_components(episode)
        elif base_id == 'C15-T02':
            camera_turn_label(episode, {})
        else:
            camera_motion(episode, {})
        dependencies.add(episode.path)
    if (base_id in NATIVE_SEMANTIC_USD
            and 'operator_program' not in template and receipt.get('source_directory')):
        capture = _capture(record, base, receipt)
        capture.native_stage_file()
        capture.file('evidence.json')
        if base_id in SEMANTIC_ATTRIBUTES:
            from capabilities.dataset_authoring.fixed_geometry import semantic_target_ids

            attribute = SEMANTIC_ATTRIBUTES[base_id]
            targets = semantic_target_ids(capture, attribute)
            if not targets:
                raise EvidenceDependencyError(
                    f'This capture has no {SEMANTIC_REQUIREMENTS[attribute]}.', 'native_scene_geometry')
            if attribute == 'front_axis':
                available = _check_visible_targets(capture, record, targets)
                if admission is not None:
                    admission['visible_target_ids'] = available
        if base_id in SEMANTIC_PART_TEMPLATES and not semantic_part_targets(capture):
            raise ValueError('This capture has no authored semantic part on an accepted object. '
                             'Use a compatible native asset or a template for whole-object matching.')
        dependencies.update(capture.dependencies)
    if (base_id in CONTAINER_PROGRAMS and 'operator_program' not in template
            and not template.get('world_program') and receipt.get('source_directory')):
        from capabilities.dataset_authoring.stock_visibility_variants import (
            PROGRAMS, full_containment, visible_containment_targets,
        )

        capture = _capture(record, base, receipt)
        require_container_source(base_id, capture.entities())
        if PROGRAMS.get(base_id) is full_containment:
            available = visible_containment_targets(capture, indices=range(len(capture.media)))
            if admission is not None:
                admission['visible_target_ids'] = available['object']
                admission.setdefault('source_options', {})['visible_container_ids'] = available['container'][:8]
        dependencies.update(capture.dependencies)
    parameters = record.get('parameters')
    origin = record['provenance']
    recipe = origin.get('derivation')
    if (parameters and isinstance(parameters, dict) and 'operator_program' not in template
            and (validate_query := QUERY_CHECKS.get(OBJECT_PROGRAMS.get(base_id)))):
        capture = _capture(record, base, receipt)
        validate_query(capture, parameters)
        dependencies.update(capture.dependencies)
    if (base_id in ('C77-T02', 'C77-T03') and isinstance(recipe, dict) and 'native_goal' in recipe
            and 'operator_program' not in template):
        from capabilities.dataset_authoring.scene_navigation_goals import validate_goal

        _, measured = validate_goal(base_id, record, base, receipt, template.get('observation_requirements'))
        return dependencies | measured
    if (base_id in ('C77-T02', 'C77-T03') and isinstance(recipe, dict) and 'native_navigation' in recipe
            and 'operator_program' not in template):
        raise ValueError('A category navigation track cannot certify image matching or historical recall. '
                         'Request navigation_preview with this template_id for the missing evidence contract.')
    if base_id in ('C77-T02', 'C77-T03') and 'operator_program' not in template:
        from capabilities.dataset_authoring.scene_navigation_goals import require_goal_reference

        require_goal_reference(base_id, origin)
    if (base_id in ('C77-T01', 'C77-T02', 'C77-T03') and 'operator_program' not in template
            and isinstance(recipe, dict) and 'actions' in recipe and 'native_navigation' not in recipe):
        from capabilities.dataset_authoring.grid_episodes import validate_grid_views
        from capabilities.dataset_authoring.pipeline_interaction import interaction_turn

        try:
            interaction_turn(base_id, parameters, recipe)
        except (KeyError, TypeError) as error:
            raise ValueError('Grid navigation needs public parameters, seed, actions and turn') from error
        if base_id == 'C77-T02':
            dependencies.update(validate_grid_views(base_id, record, base, receipt, recipe['seed']))
        return dependencies
    if (base_id == 'C77-T01' and isinstance(recipe, dict) and 'native_navigation' in recipe
            and 'operator_program' not in template):
        from capabilities.dataset_authoring.scene_navigation import validate_native_reference

        if not origin.get('native_episode_id'):
            raise ValueError('Scene navigation requires native registered reference evidence')
        requirements = template.get('observation_requirements') or {}
        _, measured = validate_native_reference(
            record, base, receipt, recipe, requirements=requirements,
            require_initial_goal=bool(requirements.get('require_physical_interaction')))
        return dependencies | measured
    tentative = False
    if record.get('derive_answer') is not True:
        if record.get('derive_answer') is False or template['protocol']['interaction_required']:
            return dependencies
        from capabilities.task_catalog.execution_support import template_program_binding

        # For fixed programs whose parameters are themselves the oracle
        # inputs, a complete declared native recipe already defines an S3
        # feasibility probe. Captures without such a query remain reusable.
        binding = template_program_binding(template)
        if not binding:
            return dependencies
        if recipe is None:
            recipe = record.get('derivation')
        declared_recipe = (
            isinstance(recipe, dict) and recipe.get('schema') == 'benchforge.native-derivation/v1'
            and recipe.get('oracle') == binding
        )
        history_query = base_id in {'C73-T03', 'C74-T03', 'C76-T01', 'C76-T02', 'C76-T03'}
        supplied_query = (isinstance(parameters, dict) and receipt.get('source_directory')
                          and not template.get('world_program')
                          and ('operator_program' in template or binding == f'{base_id.lower()}/v1'))
        tentative = supplied_query and not (declared_recipe or history_query)
        if not (declared_recipe or history_query or supplied_query):
            return dependencies
        public_roles = {parameter['name'] for parameter in template['parameters']}
        if parameters is None and declared_recipe and binding == f'{base_id.lower()}/v1':
            parameters = recipe.get('inputs')
        if not isinstance(parameters, dict) or not public_roles <= parameters.keys():
            return dependencies
    if not isinstance(parameters, dict) or not parameters:
        return dependencies
    query = {**record, 'parameters': parameters, 'provenance': dict(origin)}
    # Explicit answer ledgers are authored separately. Probe the same program
    # independently on the current operands without trusting or editing them.
    query.pop('answer_selector', None)
    query['derive_answer'] = True
    if tentative:
        # The selected source and a draft question have different lifetimes.
        # Only a matching certified recipe is evidence of a prior binding.
        query['provenance'].pop('derivation', None)
        query['provenance'].pop('path', None)
        query['oracle_version'] = binding
        if 'operator_program' in template:
            query['provenance']['derivation'] = {'schema': 'benchforge.native-derivation/v1',
                                                 'oracle': binding, 'program': template['operator_program']}
    elif isinstance(recipe, dict):
        query['provenance']['derivation'] = dict(recipe)
    try:
        if not prepare_certified_answer(query, template, base, receipt) or not query['provenance'].get('derivation'):
            return dependencies
        _, files = derive_source_answer(template, query, base, receipt)
    except PublicInputGap:
        # A typed program may consume overlays authored only after collection.
        return dependencies
    except (EvidenceDependencyError, MissingObservation):
        raise
    except (KeyError, ValueError, TypeError, IndexError) as error:
        if tentative and admission is not None:
            # An invalid draft cannot certify an answer. Preserve the reusable
            # observation and route its exact parameter deficiency to the author.
            admission['query_revision'] = {'field': getattr(error, 'field', 'parameters'),
                                          'next': str(error)[:512]}
            return dependencies
        # A collection may name only some of the eventual public roles. The
        # complete question supplies the remaining measurement parameters.
        public_roles = {parameter['name'] for parameter in template['parameters']}
        if isinstance(error, KeyError) and error.args[0] in public_roles and error.args[0] not in query['parameters']:
            return dependencies
        raise
    if admission is not None:
        admission['oracle_replayed'] = True
    return dependencies | files


def certified_motion_label(record, receipt):
    """Determine the label only when the two public frames fix the measured segment."""
    if record['template_id'] != 'C15-T01':
        return None
    from capabilities.dataset_authoring.fixed_temporal import Trajectory, camera_motion
    from service_access.production_receipts import retained_references

    if sum(ref is not None for ref in retained_references(record['provenance'])) != 2:
        return None
    return camera_motion(Trajectory(record, receipt), {})['label']


def _file_paths(record, field, base):
    names = record.get(field, [])
    if not isinstance(names, list) or any(not isinstance(name, str) or not name.strip() for name in names):
        raise ValueError(f'{field} must be a list of nonempty file paths')
    return [str((Path(base) / name).resolve()) for name in names]


def _observation_parts(record, base):
    origin = collection_capture_origin(record)
    frames = frame_keys(origin)
    observed = frames if frames and all(frames) else _file_paths(record, 'media', base)
    if (not frames and not origin.get('native_episode_id') and not observed
            and (origin.get('derivation') or {}).get('oracle') != 'world.v1'):
        observed = [{'view_index': index} for index in static_view_indices(record, origin)]
    return [record.get('template_id'), origin.get('task_id'), origin.get('revision'),
            observed, origin.get('native_episode_id'), _file_paths(record, 'assets', base)]


def _observation_key(parts):
    return json.dumps(parts, sort_keys=True, separators=(',', ':'))


def observation_identity(record, base):
    return _observation_key(_observation_parts(record, base))


def collection_rows(source, environment):
    source = Path(source).resolve()
    version = file_version(source)
    cache = environment.setdefault('_collection_read_cache', {})
    key = (str(source), *version)
    if key not in cache:
        records, syntax = [], []
        with source.open(encoding='utf-8-sig') as stream:
            for index, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    records.append((index, production_fields(json.loads(line))))
                except json.JSONDecodeError as error:
                    syntax.append({'record': index, 'check': 'jsonl_syntax',
                                   'issue': f'Invalid JSON on line {index}, column {error.colno}: {error.msg}'})
        if file_version(source) != version:
            raise ValueError('Collection source changed while being read')
        cache[key] = (records, syntax)
    return cache[key]


def requires_question_authoring(source, environment):
    """Keep complete legacy annotations on their existing validation contract."""
    try:
        records, _ = collection_rows(source, environment)
        return any(
            isinstance(record, dict) and isinstance(record.get('template_id'), str)
            and isinstance(record.get('provenance') or record.get('s3_provenance'), dict)
            and not isinstance(record.get('question_spec'), dict)
            and record.get('production_eligible') is not False and record.get('non_production') is not True
            for _, record in records)
    except (OSError, ValueError):
        pass  # The regular validator retains its precise syntax/source diagnostics.
    return False


def addressable_observations(rows):
    """Keep unique public IDs and give every ambiguous frozen row a stable address."""
    names = Counter()
    for row in rows:
        names.update({value for value in (row.get('row_id'), row.get('item_id'))
                      if isinstance(value, str) and value})
    for index, row in enumerate(rows, 1):
        identifier = row.get('row_id') or row.get('item_id')
        if not isinstance(identifier, str) or not identifier or names[identifier] != 1:
            identifier = f'observation-{index}' if not identifier else f'observation-row-{index}'
            while identifier in names:
                identifier += '-row'
            names[identifier] = 1
        yield {**row, 'row_id': identifier}


def _observation_rows(collection, accepted, by_identity=None):
    """Index only rows in the unchanged, sealed S3 ledger."""
    if not collection.get('evidence') or not collection.get('evidence_version'):
        raise ValueError('evidence_row_id needs a frozen S3 ledger with a versioned receipt')
    path = Path(collection['evidence'])
    expected = collection['evidence_version']
    owner = current_access()
    if owner:
        path = workspace_path(path)
    identifiers = defaultdict(list)
    rows = []
    with ledger_text(path) as (stream, _):
        if not matches_version(path, expected):
            raise ValueError('The frozen S3 ledger changed before S4')
        for line in stream:
            if not line.strip():
                continue
            frozen = json.loads(line)
            identity = observation_identity(frozen, path.parent)
            if identity not in accepted:
                raise ValueError('The frozen S3 ledger includes an uncertified observation')
            if by_identity is not None:
                if identity in by_identity:
                    raise ValueError('The frozen S3 ledger repeats an observation identity')
                by_identity[identity] = frozen
            rows.append(frozen)
            # Older ledgers may have separate row and item IDs. Both refer to
            # this exact certified record; conflicting aliases stay ambiguous.
            for identifier in dict.fromkeys(
                    value for value in (frozen.get('row_id'), frozen.get('item_id'))
                    if isinstance(value, str) and value):
                identifiers[identifier].append(frozen)
        if not matches_version(path, expected):
            raise ValueError('The frozen S3 ledger changed during S4')
    # For a legacy ledger keep an ambiguous original ID ambiguous. Use the
    # deterministic alias only when it cannot shadow an existing reference.
    for row in addressable_observations(rows):
        if row['row_id'] not in identifiers:
            identifiers[row['row_id']].append(row)
    return identifiers


def _same_observation_media(base, submitted, certified):
    """Recognize a local copy, but always bind the original certified file."""
    import os
    from storage.confined_files import open_read

    if len(submitted) != len(certified):
        return False
    try:
        for candidate, original in zip(submitted, certified):
            if candidate == original:
                continue
            if candidate in certified:
                return False
            root = Path(base).resolve()
            if os.name == 'nt' and current_access() is None:
                path = (root / candidate).resolve(strict=True)
                if not path.is_relative_to(root):
                    return False
                opened = path.open('rb')
            else:
                opened = open_read(root, candidate)
            with opened as copy, Path(original).open('rb') as source:
                while block := source.read(256 * 1024):
                    if copy.read(len(block)) != block:
                        return False
                if copy.read(1):
                    return False
    except (OSError, ValueError):
        return False
    return True


def _bind_certified_views(spec, assets, media, base):
    """Canonicalize a direct view or its unique exact local copy against S3 RGB."""
    from capabilities.dataset_authoring.observation_inputs import RGBD_ROLES

    entries = spec.get('observation_inputs')
    if not isinstance(entries, list) or not isinstance(assets, list) or not media:
        return spec
    rgb = {i for i, name in enumerate(media) if re.fullmatch(r'view_[0-9]+[.]png', Path(name).name)}
    cameras = defaultdict(list)
    for index in rgb:
        cameras[int(Path(media[index]).stem[5:])].append(index)
    remap = {}
    for ref in entries:
        if not isinstance(ref, dict) or ref.get('representation') != 'image' or ref.get('source') != 'assets':
            continue
        index = ref.get('index')
        if (ref.get('role') not in (None, 'view') or type(index) is not int or not 0 <= index < len(assets)
                or not isinstance(assets[index], str) or not isinstance(ref.get('label'), str)):
            continue
        if any(pattern.search(text) for pattern in RGBD_ROLES.values()
               for text in (ref['label'], Path(assets[index]).name)):
            continue
        matches = [i for i in rgb if _same_observation_media(base, [assets[index]], [media[i]])]
        if len(matches) == 1:
            remap[index] = matches[0]

    def canonical(ref, *, declare_role=False):
        if isinstance(ref, dict) and ref.get('source') == 'media' and 'camera_index' in ref:
            camera = ref['camera_index']
            if type(camera) is not int or len(cameras[camera]) != 1:
                raise ValueError('camera_index must identify one certified RGB view in this observation')
            position, = cameras[camera]
            if 'index' in ref and (type(ref['index']) is not int or ref['index'] != position):
                raise ValueError('media index conflicts with the selected certified camera_index')
            ref = {key: value for key, value in ref.items() if key != 'camera_index'}
            ref['index'] = position
        if (not isinstance(ref, dict) or type(ref.get('index')) is not int
                or ref.get('representation', 'image') != 'image' or ref.get('role') not in (None, 'view')
                or not isinstance(ref.get('label'), str)
                or any(pattern.search(ref['label']) for pattern in RGBD_ROLES.values())):
            return ref
        if declare_role and ref.get('source') == 'media' and ref['index'] in rgb and ref.get('role') == 'view':
            return {**ref, 'role': 'rgb'}
        if ref.get('source') == 'assets' and ref['index'] in remap:
            return {**ref, 'source': 'media', 'index': remap[ref['index']],
                    **({'role': 'rgb'} if declare_role else {})}
        return ref

    bound = {**spec, 'observation_inputs': [canonical(ref, declare_role=True) for ref in entries]}
    display = spec.get('image_display')
    if isinstance(display, dict) and isinstance(display.get('evaluation'), list):
        bound['image_display'] = {**display, 'evaluation': [canonical(ref) for ref in display['evaluation']]}
    return bound


def evidence_references(record):
    """Resolve repeated selectors before any lookup, including nested S3 provenance."""
    origin = record.get('provenance', {})
    if not isinstance(origin, dict):
        raise ValueError('provenance must be an object')
    fields = {}
    for source in (record, origin):
        for name, target in (('evidence_row_id', 'evidence_row_id'), ('frozen_s3_evidence_row_id', 'evidence_row_id'),
                             ('evidence_id', 'evidence_id'), ('candidate_ref', 'evidence_id')):
            if name not in source:
                continue
            identifier = source[name]
            if not isinstance(identifier, str) or not identifier.strip():
                raise ValueError(f'{name} must be a nonempty frozen observation ID')
            if fields.setdefault(target, identifier) != identifier:
                raise ValueError(f'{name} conflicts with another {target} on this record')
    return fields


def _inherit_evidence_id(record, frozen):
    proof = frozen.get('_observation_admission') or {}
    if 'evidence_id' in record and not proof.get('evidence_id'):
        raise ValueError('evidence_id has no certified identity in this S3 receipt')
    if proof.get('evidence_id'):
        if 'evidence_id' in record and record['evidence_id'] != proof['evidence_id']:
            raise ValueError('evidence_id conflicts with the current certified observation. '
                             'Use evidence_row_id from the active S3 ledger and inherit its identity.')
        record.update(evidence_row_id=frozen['row_id'], evidence_id=proof['evidence_id'])


def _candidate_matches(record, frozen, template_ids, planned, group_ids):
    """Use only declared, versioned selectors when choosing among certified rows."""
    tid = frozen['template_id']
    if (record.get('template_id', tid) != tid or template_ids is not None and tid not in template_ids
            or not in_question_group_scope(planned, frozen, group_ids)
            or record.get('question_group', frozen.get('question_group')) != frozen.get('question_group')):
        return False
    source = frozen['provenance']
    for claims, fields in (
            (record, ('scene_task_id', 'scene_revision', 'revision', 'native_episode_id')),
            (record.get('provenance', {}), ('scene_task_id', 'scene_revision', 'task_id', 'revision', 'native_episode_id'))):
        for field in fields:
            if field in claims:
                value = source.get(field.removeprefix('scene_'))
                if type(claims[field]) is not type(value) or claims[field] != value:
                    return False
    return True


def _bind_observation_row(record, frozen, base, *, catalog=None):
    """Inherit source identity and attachments while retaining the authored query."""
    # A nullable optional selector is absent in automatic mode. The empty
    # string, in contrast, is a valid pointer to the whole answer document.
    if record.get('derive_answer') is True and record.get('answer_selector') is None:
        record = {key: value for key, value in record.items() if key != 'answer_selector'}
    record = production_fields(record)
    source = collection_capture_origin(frozen)
    refs = evidence_references(record)
    if 'evidence_row_id' in refs and refs['evidence_row_id'] not in (frozen.get('row_id'), frozen.get('item_id')):
        raise ValueError('evidence_row_id conflicts with the referenced S3 observation')
    record.update(refs)
    record.pop('candidate_ref', None)
    record.pop('frozen_s3_evidence_row_id', None)
    for key, expected in {'template_id': frozen['template_id'],
                          'scene_task_id': source['task_id'], 'scene_revision': source['revision'],
                          'revision': source['revision'],
                          'native_episode_id': source.get('native_episode_id'),
                          'native_episode_ids': source.get('native_episode_ids'),
                          'question_group': frozen.get('question_group')}.items():
        if key in record and (type(record[key]) is not type(expected) or record[key] != expected):
            raise ValueError(f'{key} conflicts with the referenced S3 observation')
    if 'catalog_task_id' in record or 'task_id' in record and record['task_id'] != source['task_id']:
        if catalog is None:
            catalog = {row['id']: row.get('task_id') for row in all_templates()}
        task = catalog.get(frozen['template_id'])
        if not task or record.get('catalog_task_id', task) != task:
            raise ValueError('catalog_task_id conflicts with the registered template task')
        if record.get('task_id', task) not in (task, source['task_id']):
            raise ValueError('task_id conflicts with the certified scene and the registered template task')
        record['catalog_task_id'] = task
    record.pop('task_id', None)
    if 's3_provenance' in record:
        raise ValueError('Use evidence_row_id with optional provenance recipe fields')
    recipe = record.get('provenance', {})
    if not isinstance(recipe, dict):
        raise ValueError('provenance must be an object')
    recipe = dict(recipe)
    for key in ('evidence_id', 'evidence_row_id', 'frozen_s3_evidence_row_id', 'candidate_ref'):
        recipe.pop(key, None)
    for alias, field in (('scene_task_id', 'task_id'), ('scene_revision', 'revision')):
        if alias in recipe:
            value = recipe.pop(alias)
            if type(value) is not type(source[field]) or value != source[field]:
                raise ValueError(f'provenance.{alias} conflicts with the referenced S3 observation')
    if isinstance(recipe.get('source'), str):
        # Author descriptions do not change the frozen source or carry authority.
        recipe.pop('source')
    conflicts = sorted(key for key, value in recipe.items() if key not in {'kind', 'path', 'derivation'}
                       and (type(value) is not type(source.get(key)) or value != source.get(key)))
    if conflicts:
        raise ValueError('provenance conflicts with the referenced S3 observation: ' + ', '.join(conflicts)
                         + '. With evidence_row_id, inherit the certified source fields. Keep only the '
                           'kind, path, and derivation fields of an authored answer recipe.')
    media = frozen['media']
    if 'media' in record:
        submitted = _file_paths(record, 'media', base)
        if submitted != media and (source.get('native_episode_id') or retained_references(source)
                                   or not _same_observation_media(base, submitted, media)):
            raise ValueError('media must retain the referenced S3 observation and its order. '
                             'Omit media to inherit the certified files from evidence_row_id.')
    if not source.get('native_episode_id') and not retained_references(source):
        declared = static_view_indices(record, {})
        if declared and (len(declared) != len(media) or any(
                Path(name).name != f'view_{view}.png' for name, view in zip(media, declared))):
            raise ValueError('view indices conflict with the referenced S3 observation')
    reference = source.get('derivation')
    if (record.get('derive_answer') is True and 'answer_selector' not in record
            and source.get('native_episode_id') and isinstance(reference, dict)
            and reference.get('schema') == 'benchforge.native-derivation/v1'
            and 'turn' in reference and 'actions' in reference):
        # A derived decision inherits the sealed actions and clock as a unit.
        if recipe.get('derivation', reference) != reference:
            raise ValueError('changes the frozen native replay. Inherit the episode using evidence_row_id and '
                             'derive_answer=true. Omit provenance.derivation, provenance.path and oracle_version. '
                             'Write question_spec with stem, context, conditions, options, response, media_labels '
                             'and parameter_bindings. Describe history_access_mode for history protocols. '
                             'Give each observation input a public label, representation, and contracted role. '
                             'Request one action at the selected turn.')
        record = dict(record)
        if isinstance(frozen.get('parameters'), dict):
            if record.setdefault('parameters', frozen['parameters']) != frozen['parameters']:
                raise ValueError('changes the parameters of the frozen native replay. Use the accepted row parameters.')
            record['parameters'] = dict(frozen['parameters'])
        record.setdefault('oracle_version', reference.get('oracle'))
    bound = {**record, 'template_id': frozen['template_id'],
             'provenance': {**source, **recipe}, 'media': media}
    if frozen.get('row_id'):
        bound['evidence_row_id'] = frozen['row_id']
    _inherit_evidence_id(bound, frozen)
    bound.setdefault('assets', frozen.get('assets', []))
    if 'question_group' in frozen:
        bound['question_group'] = frozen['question_group']
    spec = bound.get('question_spec')
    if isinstance(spec, dict) and not source.get('native_episode_id') and not retained_references(source):
        bound['question_spec'] = _bind_certified_views(spec, bound['assets'], media, base)
    if isinstance(spec, dict) and isinstance(spec.get('parameter_bindings'), dict):
        bound.setdefault('parameters', spec['parameter_bindings'])
    targets = (frozen.get('_observation_admission') or {}).get('visible_target_ids')
    if targets:
        bindings = spec.get('parameter_bindings') if isinstance(spec, dict) else None
        for fields in (bound.get('parameters'), bindings, bound.get('parameter_bindings')):
            if isinstance(fields, dict) and 'object' in fields and fields['object'] not in targets:
                raise ParameterError('object', 'Bind the same visible source ID in question_spec.parameter_bindings. '
                                     'Available IDs: ' + ', '.join(targets[:6]),
                                     actual=fields['object'], candidates=targets[:6])
    for field in ('provided_information', 'reference_frame', 'history_access_mode'):
        if field in frozen:
            bound.setdefault(field, frozen[field])
    return bound


def require_collected_question_sources(source, collection, *, template_ids=None, group_ids=None, planned=(),
                                       excluded=None, allow_question_assets=False, expected_version=None):
    """Bind each S4 row to its frozen observations before validating public attachments."""
    accepted = defaultdict(list)
    ledger = Path(collection['evidence']).resolve() if collection.get('evidence') else None
    identities = set(collection['collected_observations'])
    for identity in identities:
        template, task, revision, media, episode, assets = json.loads(identity)
        accepted[_observation_key([template, task, revision, media, episode])].append((assets, None, identity))
        views = [re.search(r'/capture/view_?([0-9]+)[.]png$', Path(name).as_posix()) for name in media
                 if isinstance(name, str)]
        if not episode and views and len(views) == len(media) and all(views):
            alias = [template, task, revision, [{'view_index': int(view[1])} for view in views], episode]
            accepted[_observation_key(alias)].append((assets, tuple(media), identity))
    records = []
    by_id = None
    catalog = None
    versions = collection.get('source_versions') or {}
    checked_versions = {}
    by_evidence = defaultdict(list)
    by_identity = {} if collection.get('measurement_feasibility') else None
    if by_identity is not None:
        by_id = _observation_rows(collection, identities, by_identity)
        certified = (collection['measurement_feasibility'].get('rows') or [])
        claimed = {(row['template_id'], row['evidence_row_id']): row['evidence_id'] for row in certified}
        if len(claimed) != len(certified):
            raise ValueError('Ambiguous observation row in the measurement receipt')
        for frozen in by_identity.values():
            proof = frozen.get('_observation_admission') or {}
            identity = proof.get('evidence_id')
            if not identity or claimed.get((frozen['template_id'], frozen['row_id'])) != identity:
                raise ValueError('The frozen S3 ledger conflicts with the certified measurement receipt')
            by_evidence[identity].append(frozen)
    with ledger_text(source, expected=expected_version) as (stream, _):
        for index, line in enumerate(stream, 1):
            if not line.strip():
                continue
            record = None
            try:
                record = production_fields(json.loads(line))
                if not isinstance(record, dict):
                    raise ValueError('must be an object')
                if 'template_id' in record and not isinstance(record['template_id'], str):
                    raise ValueError('template_id must be a string')
                refs = evidence_references(record)
                record.update(refs)
                explicit_reference = bool(refs)
                identifier = record.get('evidence_row_id') if explicit_reference else record.get('item_id')
                if catalog is None and ('task_id' in record or 'catalog_task_id' in record):
                    catalog = {row['id']: row.get('task_id') for row in all_templates()}
                # An older draft can extend the same S3 row by item ID. A complete
                # legacy provenance keeps its own exact media-binding contract.
                origin = record.get('provenance') or record.get('s3_provenance')
                implicit_reference = (
                    isinstance(identifier, str) and bool(identifier)
                    and isinstance(record.get('question_spec'), dict)
                    and 's3_provenance' not in record
                    and (origin is None or isinstance(origin, dict) and not {'task_id', 'revision'} <= origin.keys())
                    and collection.get('evidence_version') and collection.get('evidence')
                )
                # A unique source can supply omitted deterministic fields. A named
                # reference is always checked directly, never retried as a default.
                infer_source = (by_identity is not None and not explicit_reference and not implicit_reference
                                and 's3_provenance' not in record and 'media' not in record
                                and (isinstance(record.get('question_spec'), dict) or record.get('native_question') is True)
                                and not any(field in record for field in ('view_index', 'view_indices', 'static_view_index')))
                if explicit_reference or implicit_reference or infer_source:
                    if by_id is None:
                        by_id = _observation_rows(collection, identities)
                    field = 'evidence_row_id' if explicit_reference else 'item_id'
                    if infer_source or explicit_reference and identifier is None:
                        field = 'evidence_row_id' if infer_source else 'evidence_id'
                        options = by_identity.values() if infer_source else by_evidence.get(refs['evidence_id'], ())
                        matches = [row for row in options
                                   if _candidate_matches(record, row, template_ids, planned, group_ids)]
                    else:
                        matches = by_id.get(identifier, ())
                    if len(matches) == 1:
                        record = _bind_observation_row(record, matches[0], Path(source).parent, catalog=catalog)
                    elif explicit_reference or infer_source or matches:
                        choices = [key for key, rows in by_id.items() if len(rows) == 1 and (
                            not record.get('template_id') or rows[0]['template_id'] == record['template_id'])]
                        raise ValueError(
                            f'{field} must select exactly one observation in this accepted S3 shard. '
                            f'Use frozen row_id values from the collection. Available examples: {choices[:8]}')
                if (template_ids is None or record.get('template_id') in template_ids) and in_question_group_scope(
                        planned, record, group_ids):
                    *binding, assets = _observation_parts(record, Path(source).parent)
                    matches = {(media, key if by_identity is not None else None)
                               for frozen, media, key in accepted.get(_observation_key(binding), ())
                               if (assets[:len(frozen)] if allow_question_assets else assets) == frozen
                               and (not explicit_reference or by_identity is None
                                    or by_identity[key]['row_id'] == record['evidence_row_id'])}
                    if len(matches) != 1:
                        message = 'references observations outside its accepted S3 collection'
                        if not explicit_reference and collection.get('evidence_version'):
                            message += ('. Set evidence_row_id to the matching certified observation. '
                                        'Additional public images or masks go in question_assets.')
                        raise ValueError(message)
                    origin = record.get('provenance')
                    authority = origin.get('path') if isinstance(origin, dict) else None
                    if ledger and isinstance(authority, str) and (Path(source).parent / authority).resolve() == ledger:
                        raise ValueError(
                            'provenance.path points to the S3 observation ledger. Reference the frozen row '
                            'with evidence_row_id. For an oracle over accepted inputs omit answer_selector '
                            'and the ledger path and use derive_answer=true. For a measured answer provide '
                            'a separate JSON source with its answer_selector.')
                    (media, key), = matches
                    if by_identity is not None:
                        frozen = by_identity[key]
                        for path in (*frozen.get('media', ()), *frozen.get('assets', ())):
                            if path in versions and not matches_version(path, versions[path], cache=checked_versions):
                                raise ValueError('A certified S3 file changed. Select a current observation or refresh its source.')
                        if not explicit_reference and not implicit_reference and not infer_source and (
                                'task_id' in record or 'catalog_task_id' in record or
                                'scene_task_id' in record or 'scene_revision' in record or 'revision' in record
                                or 'native_episode_id' in record or 'native_episode_ids' in record):
                            record = _bind_observation_row(record, by_identity[key], Path(source).parent, catalog=catalog)
                        _inherit_evidence_id(record, by_identity[key])
                    if media is not None:
                        record['media'] = list(media)
            except (OSError, ValueError) as error:
                issue = f'S4 record {index} {error}'
                if excluded is None:
                    raise ValueError(issue) from error
                identity = record if isinstance(record, dict) else {}
                excluded.append({'record': index, 'check': 'collection_binding', 'issue': issue,
                                 **evidence_finding(error),
                                 **{key: identity[key] for key in ('template_id', 'item_id', 'evidence_row_id')
                                    if isinstance(identity.get(key), str)}})
                continue
            records.append((index, record))
    return records


def require_collection_receipts(receipts, scene_sources, claims, rejected, *, isolate=True):
    """Require the scene roster, then isolate bad supplemental claims by original row number."""
    claims = list(claims)
    try:
        receipts.require([*scene_sources, *(origin for _, origin in claims)])
        return
    except (ValueError, PermissionError, HTTPError) as error:
        if not isolate or isinstance(error, HTTPError) and error.code not in (400, 403, 404, 409):
            raise
        receipts.require(scene_sources)

    pending = [claims] if claims else []
    while pending:
        batch = pending.pop()
        try:
            receipts.require([origin for _, origin in batch])
        except (ValueError, PermissionError, HTTPError) as error:
            if isinstance(error, HTTPError) and error.code not in (400, 403, 404, 409):
                raise
            if len(batch) == 1:
                index, _ = batch[0]
                rejected[index] = str(error)
            else:
                middle = len(batch) // 2
                pending.extend((batch[middle:], batch[:middle]))


def collection_counts(arguments, selections):
    """Apply the current question group's quota to a template-scoped ledger."""
    counts = counts_for(selections)
    template = arguments.get('evidence_template')
    if template:
        return {template: arguments.get('question_group_count', counts[template])}
    return counts


def closed_attribute_shortage(environment, findings, shortfall):
    """A new view cannot add a missing authored property to frozen assets."""
    if environment.get('_partial_scene_supply') or (environment.get('accepted_scenes') or {}).get('state') != 'completed':
        return {}
    missing = {}
    for issue in findings:
        dep = issue.get('dependency') or {}
        tid = issue.get('template_id')
        if (shortfall.get(tid) and requires_source_change(dep)
                and dep.get('attribute') and dep.get('source_count') == 0 and dep.get('unverified') == 0):
            missing[tid] = dep['attribute']
    return missing


def certify_collection_sources(arguments, directory, environment, client, *, preflight=False,
                               receipts_factory=SceneReceipts, episode_validator=validate_native_episode):
    source = Path(arguments['evidence']).resolve()
    policy = environment.get('_source_policy', {})
    check_source(policy, source_path=source)
    records, syntax = collection_rows(source, environment)
    if automatic := environment.get('_program_observations'):
        present = {(row.get('template_id'), row['provenance'].get('task_id'))
                   for _, row in records if isinstance(row, dict) and isinstance(row.get('provenance'), dict)}
        extra = [row for row in automatic if (row['template_id'], row['provenance']['task_id']) not in present]
        records = [*records, *enumerate(extra, start=max((i for i, _ in records), default=0) + 1)]
    candidate_pool = environment.get('_candidate_pool')
    selections = environment['inputs'].get('selections', [])
    counts = collection_counts(arguments, selections)
    selected = arguments.get('evidence_template')
    all_planned = environment.get('_planned_question_groups') or environment['inputs'].get('question_groups', [])
    group_ids = arguments.get('question_group_ids')
    records = [(index, row) for index, row in records
               if not isinstance(row, dict) or (
                   (not selected or row.get('template_id') == selected)
                   and in_question_group_scope(all_planned, row, group_ids))]
    if candidate_pool:
        limit = candidate_pool['primary_candidates']
        if candidate_pool['lane'] == 'fallback':
            limit += candidate_pool['fallback_candidates']
        if len(records) + len(syntax) > limit:
            return {'schema': 'benchforge.collection-stage/v1', 'stage': 'S3', 'state': 'needs_evidence',
                    'validation_contract': OBSERVATION_COLLECTION, 'items': 0,
                    'required_items': sum(counts.values()), 'shortfall': dict(counts), 'per_template': {},
                    'candidate_pool': {'lane': candidate_pool['lane'], 'limit': limit,
                                       'submitted': len(records) + len(syntax), 'stopped': False},
                    'next': f'Submit at most {limit} distinct observation records in this ledger and keep '
                            'the remaining rows in reserve. Correct the ledger and retry the same S3 shard.'}
    templates = {row['id']: row for row in all_templates()}
    from pipelines.benchmark.design.measurement_feedback import candidate_priority, selection_guidance
    from pipelines.benchmark.design.supply_solver import (
        constrained, prefer_certified_supply, prefer_instance_match, shard_quantity, solve_supply, supply_slot,
    )

    contract = environment.get('_requirement_contract', {})
    measurement = selection_guidance(contract, templates, counts,
        environment.get('_template_observation_requirements', {}), {group['template_id'] for group in all_planned})
    joint = constrained(contract)
    distributions = contract.get('label_counts', {})
    slots, supply = [], []
    priorities = {}
    quotas = {tid: quota for tid, quota in instance_quotas(selections).items() if tid in counts}
    allowed = {(row['task_id'], row['revision']) for row in arguments['scene_sources']}
    origins, rejected, rejection_checks = {}, {}, {}
    for index, row in records:
        if not isinstance(row, dict) or not isinstance(row.get('template_id'), str) or row['template_id'] not in counts:
            continue
        try:
            if row.get('production_eligible') is False or row.get('non_production') is True:
                raise ValueError('Non-production observations cannot complete S3')
            origin = collection_capture_origin(row)
            if (origin['task_id'], origin['revision']) not in allowed:
                raise ValueError('Observation references a scene outside the accepted S2 revisions')
            if origin.get('kind', 'simulation') not in ('program', 'simulation', 'official'):
                raise ValueError(
                    'Observation provenance has an unsupported source kind. Use provenance.kind from '
                    'the accepted receipt: simulation, program or official. Keep its task_id and revision.')
            origins[index] = origin
        except ValueError as error:
            rejected[index] = str(error)
    receipts = receipts_factory(environment['inputs'].get('service_config'), client)
    distinct_tracks = unique_camera_tracks(environment.get('_assessment') or {})
    claims = dict(origins)
    if distinct_tracks and not all_planned and group_ids is None:
        for index, raw in records:
            if (index in origins and raw['template_id'] in CAMERA_TEMPLATES
                    and origins[index].get('native_episode_id')):
                claims[index] = {**origins[index], 'discover_camera_recordings': True}
    require_collection_receipts(receipts, arguments['scene_sources'], claims.items(), rejected)
    # Episode-only bindings have no caller-supplied frames. Select by measured motion
    # first and authorize all selected tuples together before normal S3 verification.
    pairs = {}
    for index, raw in records:
        if index not in origins or index in rejected:
            continue
        body = raw.get('body_frames_from_episode') is True
        flag = 'body_frames_from_episode' if body else 'camera_pair_from_episode'
        if raw.get(flag) is not True:
            continue
        try:
            if (not body and raw['template_id'] not in CAMERA_TEMPLATES
                    or set(raw) - {'template_id', 'row_id', flag, 'provenance'}
                    or set(origins[index]) != {'kind', 'task_id', 'revision', 'native_episode_id'}):
                raise ValueError('Episode binding cannot override explicit frame or evidence fields')
            receipt = receipts.for_record({'provenance': origins[index]})
            if body:
                requirements = episode_requirements(templates[raw['template_id']],
                    (environment.get('_assessment') or {}).get('annotations', {}))
                if requirements['motion_source'] != 'body' or not requirements['registered_trajectory']:
                    raise ValueError('Body frames require a registered body motion template')
                pairs[index] = body_frame_claim(origins[index], receipt)
            else:
                pairs[index] = camera_pair_claim(raw['template_id'], origins[index], receipt)
            if index in claims and claims[index].get('discover_camera_recordings'):
                pairs[index]['discover_camera_recordings'] = True
        except (ValueError, KeyError, OSError, TypeError, IndexError) as error:
            rejected[index] = str(error)
            rejection_checks[index] = 'native_episode'
    if pairs:
        require_collection_receipts(receipts, arguments['scene_sources'], pairs.items(), rejected)
        for index, claim in pairs.items():
            claim.pop('discover_camera_recordings', None)
            origins[index] = claim
        records = [(index, {key: value for key, value in raw.items()
                            if key not in ('camera_pair_from_episode', 'body_frames_from_episode')}
                    if index in pairs else raw) for index, raw in records]
    annotations = (environment.get('_assessment') or {}).get('annotations', {})
    contracts = {}
    planned = all_planned if group_ids is None else [group for group in all_planned
                                                   if group['id'] in group_ids]
    admitted, versions, instances = [], {}, defaultdict(list)
    issues = [] if candidate_pool else list(syntax)
    rejected_candidates = list(syntax) if candidate_pool else []
    redundant_observations = []
    navigation_instances = set()
    totals, layouts, episodes, identities, tags = Counter(), set(), {}, set(), set()
    cache, media_files, assets_checked = {}, set(), {}
    source_receipts = {}
    for index, raw in records:
        if index not in origins or index in rejected:
            continue
        receipt = source_receipts[index] = receipts.for_record({'provenance': origins[index]})
        layouts.add(receipt_layout(receipt))
    # Consume explicit rows first, then fill remaining slots from verified recordings.
    from capabilities.dataset_authoring.fixed_native import has_native_geometry

    geometry_sources = {}
    seeds, accepted_counts = {}, Counter()
    remaining = limit - len(records) - len(syntax) if candidate_pool else max(256, 8 * sum(counts.values()))
    row_ids = {row.get('row_id') for _, row in records if isinstance(row, dict)
               and isinstance(row.get('row_id'), str)}
    extras = additional_pairs(seeds, receipts, counts, accepted_counts, remaining, row_ids,
                              distinct_tracks=distinct_tracks)
    camera_tracks = set()
    original = ((index, raw, None) for index, raw in records)
    generated = ((None, raw, receipt) for raw, receipt in extras)
    extra_ids = set()
    for index, raw, extra_receipt in chain(original, generated):
        check = 'collected_observation'
        reusable_observation = None
        try:
            if not isinstance(raw, dict):
                raise ValueError('Collected observation must be an object')
            if not isinstance(raw.get('template_id'), str) or raw['template_id'] not in counts:
                if selected:
                    continue
                raise ValueError('Collected observation template is absent from the saved allocation')
            if index in rejected:
                check = rejection_checks.get(index, 'collected_observation')
                raise ValueError(rejected[index])
            if extra_receipt is not None:
                origin = collection_capture_origin(raw)
                receipt = extra_receipt
                if observation_identity(raw, source.parent) in identities:
                    continue
            else:
                origin = origins[index]
                receipt = source_receipts[index]
            template = templates[raw['template_id']]
            requirements = environment.get('_template_observation_requirements', {}).get(
                template['id'], template.get('observation_requirements', {}))
            template = {**template, 'observation_requirements': requirements}
            raw = resolve_pair_media(raw, origin)
            if template.get('world_program') or receipt.get('world_program'):
                from capabilities.dataset_authoring.world_program import verify_world_observation, world_observation

                defaults = world_observation(template, receipt)
                origin = {**defaults['provenance'], **origin}
                raw = {**defaults, **raw, 'provenance': origin}
                verify_world_observation(template, raw, receipt, source.parent)
                observation = {'media': raw['media']}
            else:
                observation = capture_observation({**raw, 's3_provenance': origin}, source.parent, receipt)
            record = {**raw, **observation, 'provenance': origin,
                      'media': [str((source.parent / path).resolve()) for path in observation['media']]}
            record.pop('_measurement_proof', None)
            record.pop('_collection_admission', None)
            files, dependencies = observation_sources(record, source.parent, receipt)
            media_files.update(files)
            assets = _file_paths(record, 'assets', source.parent)
            record['assets'] = assets
            if template['id'] not in contracts:
                contracts[template['id']] = measurement_requirements(template, annotations)
            required = contracts[template['id']]
            interactive = template['protocol']['interaction_required']
            check = 'native_episode'
            episode = episode_validator(record, receipt,
                required=required['registered_trajectory'] or interactive, interaction=interactive,
                require_registered=required['registered_trajectory'],
                robot_locomotion=annotations.get('require_robot_locomotion', False),
                required_event=required.get('event'), template=template,
                **({'require_physical_interaction': True} if required.get('require_physical_interaction') else {}))
            check = 'collected_observation'
            public_sensors = {path for native in receipt.get('native_episodes', ())
                              if native.get('id') == origin.get('native_episode_id')
                              for sensor in native.get('public_sensors', ()) for path in sensor['assets']}
            if (sensor_channels((requirements or {}).get('channels', ()))
                    or (requirements or {}).get('sensor_mount_contract') == MOUNT_CONTRACT):
                validate_observation_sensor_assets({'observation_inputs': record.get('observation_inputs')},
                    len(record['media']), assets, public_sensors, requirements=requirements,
                    sensor_episode=episode, source=origin)
            validate_public_media(record['media'], origin.get('path'))
            validate_public_assets(assets, origin.get('path'), assets_checked)
            check_source(policy, task_id=origin['task_id'], run_id=origin.get('run_id'),
                         scene_group=receipt['scene_group_id'])
            identity = observation_identity(record, source.parent)
            reusable_observation = {
                'task_id': origin['task_id'], 'revision': origin['revision'],
                'observation_id': identity,
                'evidence_id': evidence_id(identity, receipt, record),
            }
            check = 'public_view_binding'
            _require_certified_public_views(record, template, source.parent)
            check = 'query_truth_feasibility'
            admission = {}
            # S3 may have a draft binding but no question yet. Probe those
            # operands without treating the draft as an approved S4 answer.
            query = record
            if 'parameters' not in record or 'parameter_bindings' in record:
                try:
                    operands = public_bindings(template, record)
                    existing = record.get('parameters', {})
                    if operands and isinstance(existing, dict):
                        query = {**record, 'parameters': {**operands, **existing}}
                except ValueError as error:
                    admission['query_revision'] = {'field': getattr(error, 'field', 'question_spec.parameter_bindings'),
                                                   'next': str(error)[:512]}
            dependencies = set(dependencies) | _preflight_declared_query(
                query, template, source.parent, receipt, admission=admission)
            check = 'collected_observation'
            if record.get('question_group') is not None and not any(
                    group['template_id'] == record['template_id'] for group in planned):
                raise ValueError('No question group is allocated to this template in this shard')
            tag = validate_question_group_member(planned, record, receipt)
            navigation = navigation_instance(record) if interactive else None
            navigation_key = _observation_key(navigation) if navigation else None
            if navigation_key in navigation_instances:
                check = 'duplicate_navigation'
                message = ('This navigation problem is already covered. Keep one recording and use '
                           'another actor, target, route or approved scene. Repeating the same route '
                           'with a new episode ID does not fill a new slot.')
                if tag or candidate_pool:
                    raise ValueError(message)
                redundant_observations.append({'record': index, 'template_id': template['id'],
                                               'check': check, 'issue': message})
                continue
            track = (template['id'], origin['task_id'], origin['revision'], origin.get('native_episode_id'))
            owner = environment.get('_reserved_observations', {}).get(identity)
            if owner:
                check = 'duplicate_observation'
                message = f'Observation already reserved by {owner}. Replace this row with an independent view or episode.'
                if tag or candidate_pool:
                    raise ValueError(message)
                redundant_observations.append({'record': index, 'template_id': template['id'],
                                               'check': check, 'issue': message})
                continue
            if identity in identities or track in camera_tracks:
                message = ('Duplicate observation cannot fill another collection slot. '
                           'Keep the first admitted row. Replace this duplicate with an independent accepted '
                           'view or episode under the same template. Row IDs do not establish independence.')
                if tag or candidate_pool:
                    raise ValueError(message)
                redundant_observations.append({'record': index, 'template_id': template['id'],
                                               'check': 'duplicate_observation', 'issue': message})
                continue
            if tag and tag in tags:
                raise ValueError('Duplicate collected question group member')
            dependencies = set(dependencies) | set(files) | set(assets)
            if episode and episode.get('path'):
                dependencies.add(episode['path'])
            row_versions = {str(Path(path).resolve()): file_version(path) for path in dependencies}
            options = admission.pop('source_options', {})
            if targets := admission.get('visible_target_ids'):
                options['visible_target_ids'] = targets[:8]
            if episode and episode.get('path') and episode.get('version') and retained_references(origin):
                from capabilities.dataset_authoring.fixed_temporal import Trajectory

                try:
                    options['frame_map'] = Trajectory(record, receipt).frame_map()
                except (ValueError, KeyError, TypeError, OSError):
                    # Some evidence protocols have no registered trajectory clock.
                    # An unavailable mapping cannot authorize any conversion.
                    options['frame_map_status'] = 'unknown'
            proof = measurement_feasibility(query, required, replayed=admission.get('oracle_replayed', False),
                                            query_revision=admission.pop('query_revision', None),
                                            options=options)
            record['_observation_admission'] = {'schema': OBSERVATION_COLLECTION,
                'accepted_source_verified': True, 'public_files_verified': True,
                'evidence_id': reusable_observation['evidence_id'], 'measurement_feasibility': proof,
                'question_validated': False, **admission}
            candidate = (record, row_versions, tag, identity)
            coverage = None
            if template['id'] in quotas:
                coverage = certified_instance(receipt, record, episode,
                    trajectory=required['registered_trajectory'], interactive=interactive, cache=cache,
                    base=source.parent, motion_source=required['motion_source'],
                    observation_identity=quotas[template['id']].get('instance_kind') == 'observation')
            if guidance := measurement.get(template['id']):
                priorities[identity] = candidate_priority(guidance, None, receipt_layout(receipt))
            if joint:
                label = certified_motion_label(record, receipt) if template['id'] in distributions else None
                slots.append(supply_slot(template['id'], origin, receipt_layout(receipt),
                                         label=label, instance=coverage, required=bool(tag)))
                supply.append(candidate)
            elif coverage is not None:
                instances[template['id']].append((candidate, coverage))
            else:
                admitted.append(candidate)
                totals[template['id']] += 1
            if episode:
                episodes[(origin['task_id'], origin['revision'], episode['id'])] = episode.get('samples', 0)
            if navigation_key:
                navigation_instances.add(navigation_key)
            identities.add(identity)
            if distinct_tracks and template['id'] in CAMERA_TEMPLATES and episode:
                camera_tracks.add(track)
            accepted_counts[template['id']] += 1
            if extra_receipt is not None:
                extra_ids.add(identity)
            elif (template['id'] in CAMERA_TEMPLATES and not all_planned and group_ids is None
                  and not tag and not assets and 'question_spec' not in raw
                  and episode and episode.get('action') == 'record_trajectory'
                  and episode.get('path') and episode.get('version') and (distinct_tracks or len(episode.get('frames', ())) > 2)):
                key = (template['id'], origin['task_id'], origin['revision'], episode['id'])
                _, _, used = seeds.setdefault(key, (episode, receipt, set()))
                used.add(tuple(ref['job_id'] for ref in retained_references(origin) if ref))
            if tag:
                tags.add(tag)
        except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
            if extra_receipt is not None:
                # Non-qualifying segments are not errors in the submitted evidence.
                continue
            diagnostics = rejected_candidates if candidate_pool else issues
            issue = {'record': index, 'template_id': raw.get('template_id') if isinstance(raw, dict) else None,
                     'check': check, 'issue': str(error), 'status': 'rejected'}
            recovery = {
                'native_episode': 'bind_or_collect_native_episode',
                'duplicate_observation': 'replace_reserved_observation',
                'public_view_binding': 'bind_or_capture_required_views',
                'query_truth_feasibility': 'revise_query_or_bind_compatible_observation',
            }.get(check)
            if recovery:
                issue.update(owner_stage='S3', recovery=recovery)
            if reusable_observation is not None and check in ('public_view_binding', 'query_truth_feasibility'):
                issue['certified_observation'] = reusable_observation
            if isinstance(error, EvidenceDependencyError):
                issue['dependency'] = error.dependency
                if requires_source_change(error.dependency):
                    issue.update(owner_stage='S3', recovery='replace_collection_evidence')
            if isinstance(error, ParameterError):
                issue.update(field=error.field, next=error.expected)
            if (check == 'query_truth_feasibility' and isinstance(error, EvidenceDependencyError)
                    and error.dependency.get('kind') in ('native_scene_geometry', 'native_container_geometry',
                                                        'native_entity_geometry')
                    and requires_source_change(error.dependency)):
                from capabilities.task_catalog.execution_support import execution_template_id
                from pipelines.benchmark.design.item_supply import _target_values

                kind = error.dependency['kind']
                attribute = error.dependency.get('attribute') or SEMANTIC_ATTRIBUTES.get(execution_template_id(template))
                if error.dependency.get('geometry') == 'world_axis_aligned_box':
                    attribute = 'axis_aligned_solid_box'
                minimum = error.dependency.get('required', 1)
                key = kind, attribute, minimum
                if key not in geometry_sources:
                    examples = []
                    unknown = 0
                    for scene in receipts.require(arguments['scene_sources']):
                        if kind == 'native_scene_geometry' and not has_native_geometry(scene):
                            continue
                        if attribute:
                            targets = _target_values(scene, attribute)
                            if targets is None:
                                unknown += 1
                            if not targets or len(targets) < minimum:
                                continue
                        examples.append({'task_id': scene['task_id'], 'revision': scene['revision']})
                    geometry_sources[key] = {'kind': kind, 'source_count': len(examples),
                                             'examples': examples[:3]}
                    if attribute:
                        geometry_sources[key].update(attribute=attribute, unverified=unknown)
                issue['dependency'] = {**error.dependency, **geometry_sources[key]}
            diagnostics.append(issue)
    witness = None
    coverage_rows = {}
    if joint:
        known_distributions = {tid: quantities for tid, quantities in distributions.items()
                               if tid in counts and tid == 'C15-T01'
                               and all(slot['label'] is not None for slot in slots if slot['template'] == tid)}
        available_contract = {**contract, 'label_counts': known_distributions}
        global_scope = counts == counts_for(selections)
        witness = solve_supply(available_contract, slots, counts, quotas,
                               labels=bool(known_distributions), global_scope=global_scope)
        if priorities:
            witness = prefer_certified_supply(witness, available_contract, slots, counts, quotas,
                [priorities.get(candidate[3], 0) for candidate in supply], global_scope=global_scope)
        witness['pending_label_templates'] = sorted((distributions.keys() & counts.keys()) - known_distributions.keys())
        for index in witness['selected']:
            candidate = supply[index]
            tid = slots[index]['template']
            admitted.append(candidate)
            totals[tid] += 1
            if tid in quotas:
                coverage_rows.setdefault(tid, []).append(slots[index]['instance'])
        if any(key.startswith(('layout/', 'layouts/')) for key in witness['deficits']):
            issues.append({'check': 'layout_counts', 'issue': 'Collect the missing certified layouts',
                           'deficits': witness['deficits']})
        if any(key.startswith('label/') for key in witness['deficits']):
            issues.append({'check': 'distribution', 'issue': 'Collect native observations for the missing motion labels',
                           'deficits': witness['deficits']})
    elif candidate_pool:
        selected_rows = [candidate for candidate in admitted if candidate[2]]
        selected_ids = {candidate[3] for candidate in selected_rows}
        selected_counts = Counter(candidate[0]['template_id'] for candidate in selected_rows)
        if any(priorities.values()):
            admitted.sort(key=lambda candidate: -priorities.get(candidate[3], 0))
        for candidate in admitted:
            tid = candidate[0]['template_id']
            if candidate[3] not in selected_ids and selected_counts[tid] < counts[tid]:
                selected_rows.append(candidate)
                selected_counts[tid] += 1
        admitted = selected_rows
        totals = selected_counts
    elif any(priorities.values()):
        admitted.sort(key=lambda candidate: -priorities.get(candidate[3], 0))
    for tid, quota in (() if joint else quotas.items()):
        candidates = instances[tid]
        observations = [coverage for _, coverage in candidates]
        required = [index for index, (candidate, _) in enumerate(candidates) if candidate[2]]
        picked = match_instances(quota, observations, required=required)
        if measurement.get(tid):
            picked = prefer_instance_match(picked, quota, observations, set(required),
                [priorities.get(candidate[3], 0) for candidate, _ in candidates])
        coverage_rows[tid] = [candidates[index][1] for index in picked]
        admitted.extend(candidates[index][0] for index in picked)
        totals[tid] = len(picked)
    coverage = instance_progress(quotas, coverage_rows)
    shortfall = {tid: count-totals[tid] for tid, count in counts.items() if totals[tid] < count}
    for tid, row in coverage.items():
        if not coverage_ready({tid: row}):
            issues.append({'template_id': tid, 'check': 'instance_quota', 'issue': 'Collected observations do not cover the frozen instance quota'})
    admitted_tags = {candidate[2] for candidate in admitted if candidate[2]}
    if missing_question_group_members(planned, counts, admitted_tags):
        issues.append({'check': 'question_group_members', 'issue': 'Collected observations are missing planned group members'})
    for _, dependencies, _, _ in admitted:
        versions.update(dependencies)
    quantity = shard_quantity(environment, counts, totals)
    complete = quantity['delivery_satisfied'] and not issues and bool(admitted)
    if not complete:
        issues.extend(redundant_observations)
    frozen = source
    evidence_index = None
    # A label may depend on which valid segment or parameterization S4 asks
    # about. Preserve certified alternates for that template until truth exists.
    observations = list(admitted)
    if complete and contract.get('label_counts'):
        picked = set(witness['selected'])
        observations.extend(candidate for index, candidate in enumerate(supply)
                            if index not in picked and slots[index]['template'] in contract['label_counts'])
        for _, dependencies, _, _ in observations[len(admitted):]:
            versions.update(dependencies)
    indexed = list(addressable_observations([record for record, _, _, _ in observations]))
    feasibility = measurement_summary(indexed, contracts, chain(issues, rejected_candidates))
    if complete and not preflight:
        workspace = environment.get('_workspace') or str(source.parent)
        frozen, versions = freeze_collection(workspace, source,
            [(record, index) for index, record in enumerate(indexed)], {}, versions)
        from capabilities.dataset_authoring.question_group_receipts import register_collection_evidence

        evidence_index = register_collection_evidence(
            [(record, receipts.for_record(record)) for record, _, _, _ in observations], source.parent, environment)
    # Occupied discovery targets are a planning hint only. Preserve the
    # exact capture IDs for authorization, S4 evidence binding and replay.
    occupied = set()
    if navigation_instances:
        for record, _, _, _ in observations:
            if navigation := navigation_instance(record):
                recipe = record['provenance']['derivation']
                route = recipe['reference']['derivation'] if 'native_goal' in recipe else recipe
                occupied.add((record['template_id'], navigation['task_id'], navigation['revision'],
                              navigation['body_path'], route['native_navigation']['category']))
    added = sum(identity in extra_ids for _, _, _, identity in observations)
    shortage = {} if complete else closed_attribute_shortage(environment, chain(issues, rejected_candidates), shortfall)
    revision = {}
    if shortage:
        revision = {'state': 'needs_plan_revision', 'wait_for': 'input_revision',
                    'missing_native_attributes': shortage,
                    'issue': f'No eligible source in the accepted roster supplies {shortage}.',
                    'next': 'Revise the execution plan within the original contract. Choose an authorized '
                            'compatible source or an equivalent feasible template for the same requested '
                            'capability. Do not repeat captures of unchanged assets or invent attributes.'}
    return {'schema': 'benchforge.collection-stage/v1', 'stage': 'S3',
        'state': 'completed' if complete else 'needs_evidence', 'validation_contract': OBSERVATION_COLLECTION,
        'validation_scope': 'accepted sources, certified observations, native episodes and collection coverage',
        'evidence': str(frozen), 'evidence_version': file_version(frozen), 'source_versions': versions,
        'submitted_evidence': str(source), 'collection_revision': frozen.parent.name if frozen != source else None,
        'items': len(admitted), 'required_items': sum(counts.values()), 'per_template': dict(totals), 'shortfall': shortfall,
        'quantity_status': quantity['quantity_status'],
        **({'selection_witness': witness} if witness is not None else {}),
        'scene_sources': arguments['scene_sources'],
        'used_scene_sources': [{'task_id': tid, 'revision': revision} for tid, revision in sorted({
            (record['provenance']['task_id'], record['provenance']['revision']) for record, _, _, _ in observations})],
        'collected_observations': [identity for _, _, _, identity in observations],
        'measurement_feasibility': feasibility,
        **({'navigation_targets': sorted(occupied)} if occupied else {}),
        **({'evidence_index': evidence_index} if evidence_index else {}),
        'collection': {'records': len(observations), 'scenes': len(layouts), 'media_files': len(media_files),
                       'native_episodes': len(episodes), 'native_samples': sum(episodes.values())},
        **({'additional_camera_pairs': added} if added else {}),
        'annotations': {'items': 0}, 'question_authoring_required': True,
        **({'instance_coverage': coverage} if quotas else {}),
        **({'issues': issues, 'issue': issues[0]['issue']} if issues else {}),
        **({'redundant_observations': redundant_observations} if complete and redundant_observations else {}),
        **({'candidate_pool': {'lane': candidate_pool['lane'], 'limit': limit, 'submitted': len(records) + len(syntax),
                               'rejected': len(rejected_candidates), 'diagnostics': rejected_candidates}}
           if candidate_pool else {}),
        'next': ('S3 observations are accepted. Author questions against this exact collection; supply bindings.question_evidence to continue S4.'
                 if complete else 'Repair the listed observation provenance or coverage and resume S3; question wording is not required.'),
        **revision}
