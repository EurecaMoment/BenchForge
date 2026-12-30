"""Service-managed reproducible scenes for measurements over parameterized worlds."""
import json
import tempfile
from pathlib import Path

from capabilities.dataset_authoring.world_program import profile_for, world_group, world_task
from capabilities.scene_library.inventory import PROFILE_SCHEMA
from capabilities.task_catalog.registry import world_program


# Disjoint effective seeds keep different partitions from rendering the same
# requested seed. The group omits the query and difficulty to pin all derivatives.
SEED_BLOCK = 1 << 48
SPLITS = ('train', 'dev', 'test', 'sealed', 'curriculum_dev', 'selection_dev')


def program_sources(specifications, split, templates):
    """Expand the explicit S1 request, including the approved template version."""
    if not isinstance(specifications, list) or split not in SPLITS:
        raise ValueError('Program worlds require a list and an explicit dataset split')
    sources = {}
    for spec in specifications:
        required = {'template_id', 'seed', 'profile_id', 'difficulty'}
        if not isinstance(spec, dict) or not required <= spec.keys() <= required | {'count'}:
            raise ValueError('A program world needs template_id, profile_id, seed, difficulty and optional count')
        tid = spec['template_id']
        template = templates.get(tid) if isinstance(tid, str) else None
        parameters = {key: spec[key] for key in ('seed', 'profile_id', 'difficulty')}
        profile = profile_for(parameters)
        if not template or template.get('world_program') != world_program(profile['id']):
            raise ValueError('Choose a registered profile for a template allocated by the plan')
        count = spec.get('count', 1)
        if (type(count) is not int or count < 1 or count + len(sources) > 1000
                or parameters['seed'] + count > SEED_BLOCK):
            raise ValueError('Program worlds require a 48-bit seed and 1..1000 scenes per request')
        for offset in range(count):
            seed = (1 + SPLITS.index(split)) * SEED_BLOCK + parameters['seed'] + offset
            identity = f"pw1.{profile['id']}.{seed}.{parameters['difficulty']}"
            if identity in sources:
                raise ValueError('Duplicate world recipe. Select a distinct seed or profile.')
            sources[identity] = tid
    return sources


def program_recipe(task_id):
    try:
        profile, seed, level = task_id.removeprefix('pw1.').rsplit('.', 2)
        parameters = {'profile_id': profile, 'seed': int(seed), 'difficulty': int(level)}
    except ValueError as error:
        raise ValueError('Invalid world scene reference') from error
    profile_for(parameters)
    block = parameters['seed'] // SEED_BLOCK
    if (not 1 <= block <= len(SPLITS)
            or task_id != f"pw1.{profile}.{parameters['seed']}.{parameters['difficulty']}"):
        raise ValueError('World scene reference differs from its canonical recipe')
    return parameters, SPLITS[block - 1]


def _materialize(directory, template, parameters):
    # A reader racing creation sees either no directory or one complete immutable capture.
    with tempfile.TemporaryDirectory(dir=directory.parent) as scratch:
        root = Path(scratch) / 'scene'
        root.mkdir()
        public, _ = world_task(template, parameters, root / 'capture')
        media = [Path(path).relative_to(root).as_posix() for path in public['images']]
        (root / 'program.json').write_text(json.dumps(parameters), encoding='utf-8')
        manifest = {name: (root / name).stat().st_size for name in ['program.json', *media]}
        from capabilities.scene_authoring.validation.evidence_versions import freeze_artifact_integrity

        integrity = freeze_artifact_integrity(root, manifest)
        (root / 'receipt.json').write_text(json.dumps(integrity), encoding='utf-8')
        try:
            root.rename(directory)
        except OSError:
            if not directory.is_dir():
                raise


def program_inventory(parameters, group, views):
    """Use the registered world profile without attributing native sensor measurements to it."""
    profile = profile_for(parameters)
    if world_group(parameters) != group:
        raise ValueError('World group differs from its registered recipe')
    family = profile['scene_family']
    layout = profile['scene_profile']
    name = f"{family} {layout}".replace('_', ' ').title()
    tags = ['source.program_world', 'family.' + family, 'layout.' + layout,
            'input.' + profile['input_mode']]
    tags.extend('capability.' + key for key in profile['primary_capabilities'])
    return {'schema': PROFILE_SCHEMA, 'physical_id': group, 'name': name, 'views': views,
            'description': f"{name} generated from the {profile['id']} profile at difficulty {parameters['difficulty']}.",
            'tags': tags, 'probed': False}


def program_scene(root, task_id, revision):
    """The service owns all artifact paths and reconstructs the recipe from the requested ID."""
    if type(revision) is not int or revision != 0:
        raise ValueError('World program revisions are immutable. Request a new recipe.')
    parameters, split = program_recipe(task_id)
    program = world_program(parameters['profile_id'])
    template = {'world_program': program}
    directory = Path(root).resolve() / task_id
    if directory.resolve() != directory or directory.is_symlink():
        raise ValueError('Program scene must stay inside service storage')
    if not directory.exists():
        _materialize(directory, template, parameters)
    receipt = directory / 'receipt.json'
    if receipt.is_symlink() or not receipt.is_file():
        raise ValueError('Incomplete program scene receipt')
    manifest = json.loads(receipt.read_text(encoding='utf-8'))
    from capabilities.scene_authoring.validation.evidence_versions import freeze_artifact_integrity

    if (not manifest or list(manifest) != ['program.json', *[f'capture/{i}.png' for i in range(len(manifest)-1)]]
            or any((directory / name).resolve() != directory / name for name in manifest)
            or manifest != freeze_artifact_integrity(directory, manifest)
            or json.loads((directory / 'program.json').read_text(encoding='utf-8')) != parameters):
        raise ValueError('Program scene evidence changed after acceptance')
    group = world_group(parameters)
    artifacts = [str(directory / name) for name in manifest]
    return {
        'task_id': task_id, 'revision': revision, 'scene_id': task_id, 'run_id': task_id,
        'scene_group_id': group, 'source_directory': str(directory), 'split': split,
        'inventory': program_inventory(parameters, group, len(artifacts) - 1),
        'world_program': program, 'world_parameters': parameters, 'world_media': artifacts[1:],
        'world_integrity': manifest,
        'artifacts': artifacts, 'capture_token': task_id, 'native_episodes': [],
        'state': 'accepted', 'authority': 'production-service-task-record',
    }
