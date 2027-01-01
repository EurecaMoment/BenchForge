"""Run native benchmark interactions through the configured Isaac CPU runtime."""
import json
import os
from pathlib import Path
import subprocess
import sys

from capabilities.dataset_authoring.legacy_answers import canonical_parameter
from capabilities.dataset_authoring.route_graph import unique_choice
from capabilities.task_catalog.execution_support import NATIVE_EPISODES, native_interaction_parameters


def _worker_environment():
    source = Path(__file__).resolve().parents[2]
    isaac = source.parent / 'third_party' / 'IsaacSim4A100'
    interpreter_path = os.environ.get('BENCHFORGE_ISAAC_CPU_PYTHON')
    if not interpreter_path and (service_config := os.environ.get('BENCHFORGE_SERVICE_CONFIG')):
        from service_access.scene_service import load_service_client_config

        config = load_service_client_config(service_config, require_operator_token=False, require_scene_policy=False)
        interpreter_path = config.get('isaac_cpu_python')
    interpreter = Path(interpreter_path or sys.executable)
    if not interpreter.is_absolute() or not interpreter.is_file() or not (isaac / 'tianshu' / 'physics.py').is_file():
        raise ValueError('Set BENCHFORGE_ISAAC_CPU_PYTHON to the installed Isaac CPU PhysX runtime')
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join(map(str, (source, isaac, isaac / 'a100')))}
    return interpreter, env


def runtime_version():
    """Read the distribution in the configured worker, which rechecks it at execution."""
    interpreter, env = _worker_environment()
    try:
        result = subprocess.run(
            [str(interpreter), '-c', "from importlib.metadata import version; print(version('ovphysx'))"],
            capture_output=True, text=True, encoding='utf-8', env=env, timeout=10, check=True)
    except (subprocess.SubprocessError, OSError) as error:
        raise ValueError('The configured Isaac CPU worker could not report its ovphysx version.') from error
    actual = result.stdout.strip()
    if not actual or len(actual.splitlines()) != 1:
        raise ValueError('The configured Isaac CPU worker returned an ambiguous ovphysx version.')
    return actual


def native_run(template_id, parameters, actions=(), *, initial_only=False):
    if template_id in NATIVE_EPISODES:
        frozen = native_interaction_parameters(template_id)
        conflicts = [key for key in frozen.keys() & parameters.keys() if parameters[key] != frozen[key]]
        if conflicts:
            raise ValueError('Native manipulation parameters differ from the registered scene: ' + ', '.join(sorted(conflicts)))
    interpreter, env = _worker_environment()
    request = {'template_id': template_id, 'parameters': parameters, 'actions': actions, 'initial_only': initial_only}
    try:
        response = subprocess.run(
            [str(interpreter), '-m', 'capabilities.dataset_authoring.physx_episode_worker'],
            input=json.dumps(request, ensure_ascii=False, allow_nan=False),
            capture_output=True, text=True, encoding='utf-8', env=env, timeout=60, check=False,
        )
    except (TimeoutError, subprocess.TimeoutExpired, OSError) as error:
        raise ValueError('The isolated CPU PhysX worker could not complete the episode') from error
    records = [line.removeprefix('BENCHFORGE_RESULT ') for line in response.stdout.splitlines()
               if line.startswith('BENCHFORGE_RESULT ')]
    if response.returncode or len(records) != 1:
        detail = response.stderr.strip().splitlines()
        message = detail[-1] if detail else 'missing result'
        raise ValueError('Native CPU PhysX execution failed: ' + message)
    return json.loads(records[0])


def native_answer(template_id, parameters, derivation):
    actions = derivation['actions']
    result = native_run(template_id, parameters, actions)
    turn = derivation['turn']
    if not result['success'] or type(turn) is not int or not 0 <= turn < len(actions):
        raise ValueError('Bind the answer to an executed action in a successful native episode')
    action = result['trajectory'][turn]['action']
    return {'action': json.dumps(action, ensure_ascii=False, sort_keys=True, separators=(',', ':'))}


def release_outcome(parameters):
    outcome = native_run('C47-T01', parameters)
    expected = 'landed' if outcome['landed'] else 'still airborne'
    return unique_choice(parameters['options'], lambda option: canonical_parameter(option) == expected)
