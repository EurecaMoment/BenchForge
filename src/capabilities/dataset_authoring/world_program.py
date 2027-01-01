"""Execute a frozen world recipe and bind its public observation to the scene receipt."""
import json
from functools import lru_cache
from pathlib import Path

from capabilities.task_catalog.registry import contract_reference, profile_templates, world_program
from capabilities.dataset_authoring.evidence_dependency import ParameterError


@lru_cache(maxsize=1)
def _profiles():
    return {profile['id']: profile for profile in profile_templates()}


def profile_for(parameters):
    if not isinstance(parameters, dict) or set(parameters) != {'profile_id', 'seed', 'difficulty'}:
        raise ValueError('World execution needs exactly profile_id, seed and difficulty')
    profile = parameters['profile_id']
    if not isinstance(profile, str) or profile not in _profiles():
        raise ParameterError('profile_id', 'Select an exact registered generation profile.', actual=profile)
    if type(parameters['seed']) is not int or not 0 <= parameters['seed'] < 2**63:
        raise ParameterError('seed', 'World seed must be a nonnegative 63-bit integer.', actual=parameters['seed'])
    if type(parameters['difficulty']) is not int or parameters['difficulty'] not in (1, 2, 3):
        raise ParameterError('difficulty', 'World difficulty must be 1, 2 or 3.',
                             actual=parameters['difficulty'], candidates=[1, 2, 3])
    return _profiles()[profile]


def world_group(parameters):
    """Different queries on the same layout and seed share one scene quota."""
    profile = profile_for(parameters)
    return f"{profile['scene_family']}/{profile['scene_profile']}/world_{parameters['seed']:06d}"


def world_task(template, parameters, media_directory=None, *, intervention=None):
    from capabilities.dataset_authoring.spatial.generation import make_item

    profile = profile_for(parameters)
    if not template.get('world_program') or world_program(profile['id']) != template['world_program']:
        raise ValueError('Generation profile does not implement the requested measurement')
    group = world_group(parameters)
    options = {} if intervention is None else {'intervention': intervention}
    public, private = make_item(profile, parameters['seed'], parameters['difficulty'], group,
                                media_directory, **options)
    private.update(template_id=profile['id'], scene_group=group, **contract_reference(profile['id']))
    return public, private


def world_spec(public, parameters):
    """Publish only the actual observable inputs. Generator parameters stay private."""
    stem = public['question'].removesuffix(' Return only the JSON answer.')
    response = ('Return one JSON action per turn and use the next observation.'
                if public['interaction'] else 'Return a JSON object with the result in the "answer" field.')
    return {
        'stem': stem, 'response': response,
        'context': [json.dumps(public['inputs'], ensure_ascii=False, allow_nan=False)] if public['inputs'] else [],
        'conditions': ['Use the supplied observations and the stated coordinate conventions.'],
        'media_labels': [f'Observation {index + 1}' for index in range(len(public['images']))],
        'options': [], 'parameter_bindings': dict(parameters),
    }


def world_observation(template, receipt):
    parameters = receipt.get('world_parameters')
    if (receipt.get('authority') != 'production-service-task-record' or receipt.get('state') != 'accepted'
            or not template.get('world_program') or receipt.get('world_program') != template['world_program']):
        raise ValueError('The accepted scene does not provide this world program')
    public, _ = world_task(template, parameters)
    base = Path(receipt['source_directory'])
    public['images'] = receipt['world_media']
    origin = {'kind': 'program', 'task_id': receipt['task_id'], 'revision': receipt['revision'],
              'path': str(base / 'program.json'),
              'derivation': {'schema': 'benchforge.native-derivation/v1',
                             'oracle': 'world.v1', 'inputs': dict(parameters)}}
    return {
        'template_id': template['id'], 'provenance': origin,
        'media': public['images'], 'parameters': dict(parameters), 'oracle_version': 'world.v1',
        'provided_information': ['Public observations and task conditions'],
        'reference_frame': 'Coordinates and units as specified by the question and observations',
        'derive_answer': True, 'question_spec': world_spec(public, parameters),
    }


def verify_world_observation(template, record, receipt, base):
    expected = world_observation(template, receipt)
    origin = record['provenance']
    if (origin.get('kind') != 'program' or origin.get('task_id') != receipt['task_id']
            or type(origin.get('revision')) is not int or origin['revision'] != receipt['revision']
            or origin.get('derivation') != expected['provenance']['derivation']
            or record.get('template_id') != template['id'] or record.get('oracle_version') != 'world.v1'
            or record.get('parameters') != expected['parameters'] or record.get('assets')
            or record.get('retained_interaction') or origin.get('native_episode_id')):
        raise ValueError('World evidence differs from the service-accepted program and parameters')
    profile_for(record['parameters'])
    if [str((Path(base) / path).resolve()) for path in record.get('media', [])] != expected['media']:
        raise ValueError('World evidence must include the ordered accepted observations')
    spec = record.get('question_spec') or {}
    # Preserve the measured query and all public inputs. Additional authoring is
    # subject to the normal presentation, repair and independent review checks.
    if any(spec.get(key) != expected['question_spec'][key] for key in ('stem', 'context', 'parameter_bindings')):
        raise ValueError('Question must preserve the registered world query and public data')
    return Path(expected['provenance']['path'])
