"""Public presentation of a certified native C77 navigation episode.

The private geometry, native command trace, scoring predicate and attachments
are unchanged. Only registered camera facts are presented as observations.
"""
from capabilities import legacy_input as historic

from copy import deepcopy

PROJECTION = 'benchforge.native-navigation-public/v3'
LEGACY_PROJECTION = 'benchforge.native-navigation-public/v2'
SUPPORTED_PROJECTIONS = (PROJECTION, LEGACY_PROJECTION)
FRAME = ('World XY plane: +X points east and +Y points north. The returned position is [row, col]. '
         'Rows increase to the south and columns to the east. Relative displacement in metres is '
         '(X, Y) = 0.5 * (col, -row).')
OBSERVATION = ('Each action reports the certified grid position, legal moves and stopping condition. '
               'Only cells with registered camera observations report visible object categories, '
               'approximate bearings and distance bands. The status unmeasured_cell indicates no registered camera '
               'observation. An empty object list does not imply that the cell is empty. Public object IDs '
               'are neutral identifiers local to this episode.')
MOVE = 'Each directional action moves one cell (0.5 m) north, east, south or west if the move is legal.'

# Reconstruct only the exact frozen v2 wording during receipt verification.
_V2_FRAME = (f'{historic.world}XY{historic.plane}{historic.comma}+X{historic.toward_east}{historic.list_separator}+Y{historic.toward_north}{historic.period}{historic.returned} position {historic.is_value} [row,col]{historic.comma}'
             f'row {historic.positive_south}{historic.comma}col {historic.positive_east}{historic.semicolon}{historic.relative_displacement} (X,Y)=0.5×(col,-row) {historic.meter}{historic.period}')
_V2_OBSERVATION = (f'{historic.certified_position}{historic.list_separator}{historic.legal_moves_and_stop}{historic.period}{historic.registered_cells_only}'
                   f'{historic.visible_categories}{historic.list_separator}{historic.bearings_and_distances}{historic.semicolon}unmeasured_cell {historic.unmeasured}{historic.comma}'
                   f'{historic.empty_list_constraint}{historic.period}{historic.public_object}ID{historic.local_identifier}{historic.period}')


def _wording(version):
    if version == PROJECTION:
        return FRAME, MOVE, OBSERVATION
    if version == LEGACY_PROJECTION:
        return _V2_FRAME, f'{historic.directional_action}0.5{historic.grid_meters}{historic.period}', _V2_OBSERVATION
    raise ValueError('Unrecognized public navigation projection')


def _grid(derivation):
    grid = derivation.get('native_navigation', {})
    if grid.get('schema') != 'benchforge.certified-scene-navigation/v1':
        raise ValueError('Public navigation projection requires a certified native C77 grid')
    return grid


def project_observation(derivation, observation):
    grid = _grid(derivation)
    cards = grid.get('reference_cards', {})
    identities = sorted({(item['label'] if 'label' in item else item['category'], item['id'])
                         for card in cards.values() for item in card})
    aliases = {identifier: f'obj_{index:03d}'
               for index, (_, identifier) in enumerate(identities, 1)}
    key = ','.join(map(str, observation['position']))
    measured = key in cards
    return {**observation,
            'objects': [{**item, 'id': aliases[item['id']]} for item in cards[key]] if measured else [],
            'position_order': ['south_row', 'east_column'],
            'observation_status': 'registered_camera_observation' if measured else 'unmeasured_cell'}


def project_interaction(derivation, interaction, *, version=PROJECTION):
    if version not in SUPPORTED_PROJECTIONS:
        raise ValueError('Unrecognized public navigation projection')
    return {**interaction,
            'initial_observation': project_observation(derivation, interaction['initial_observation']),
            'observation_format': version}


def project_metadata(source, *, version=PROJECTION):
    frame, _, observation = _wording(version)
    obsolete = f'{historic.previous_position}{historic.list_separator}{historic.categories_and_bearings}{historic.list_separator}{historic.distance_bins}{historic.period}'
    information = [entry for entry in source['provided_information'] if entry != obsolete]
    if version == PROJECTION:
        information = [observation if line == _V2_OBSERVATION else line for line in information]
    if observation not in information:
        information.append(observation)
    return {'provided_information': information, 'reference_frame': frame}


def project_spec(spec, *, version=PROJECTION):
    frame, move, observation = _wording(version)
    category = spec.get('parameter_bindings', {}).get('category')
    if not isinstance(category, str) or not category.strip():
        raise ValueError('Public navigation question requires the frozen target category')
    revised = deepcopy(spec)
    if version == LEGACY_PROJECTION:
        revised['stem'] = (f'{historic.steer_agent}{historic.comma}{historic.find_category}{historic.open_quote}{category}{historic.close_quote}{historic.matching_target}{historic.comma}'
                           f'{historic.any_target}0.65{historic.stop_radius}{historic.period}')
    else:
        # Translate only the fixed v2 defaults. Keep every author-defined constraint.
        defaults = dict(zip(_wording(LEGACY_PROJECTION), (frame, move, observation), strict=True))
        revised['conditions'] = [defaults.get(line, line) if isinstance(line, str) else line
                                 for line in revised['conditions']]
        revised['stem'] = (f'From the starting view, steer the mobile agent toward an object with '
                           f'the public category "{category}". Stop at a legal position within '
                           '0.65 m of any matching target.')
    obsolete = f'{historic.world}+X{historic.east_axis}{historic.list_separator}+Y{historic.north_axis}{historic.comma}{historic.direction_step}0.5{historic.grid_meters}{historic.period}'
    conditions = [entry for entry in revised['conditions'] if entry != obsolete]
    for entry in (frame, move, observation):
        if entry not in conditions:
            conditions.append(entry)
    revised['conditions'] = conditions
    return revised


def projected_item_fields(question, authority, *, version=PROJECTION):
    if authority['template_id'] != 'C77-T01':
        raise ValueError('Public navigation projection is restricted to the native C77 template')
    derivation = authority['source_provenance']['derivation']
    _grid(derivation)
    from capabilities.dataset_authoring.pipeline_interaction import initial_observation

    interaction = {'protocol': 'C77-T01',
                   'initial_observation': initial_observation('C77-T01', authority['parameters'], derivation)}
    return {**project_metadata(question, version=version),
            'interaction': project_interaction(derivation, interaction, version=version)}
