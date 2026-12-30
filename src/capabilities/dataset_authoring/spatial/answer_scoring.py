"""Scoring rules for frozen program answer and interaction contracts."""
import json
import math
from capabilities.dataset_authoring.spatial.task_generators.graph import path_cost
from capabilities.dataset_authoring.spatial.environments import environment


def _compare_program(actual, expected, atol=.08):
    """Compare structures with finite numbers and strict booleans."""
    if isinstance(expected, bool):
        return type(actual) is bool and actual == expected
    if isinstance(expected, (int, float)):
        if type(actual) not in (int, float):
            return False
        try:
            return math.isfinite(actual) and abs(actual - expected) <= atol
        except OverflowError:
            return False
    if isinstance(expected, list):
        return (isinstance(actual, list) and len(actual) == len(expected)
                and all(_compare_program(a, b, atol) for a, b in zip(actual, expected)))
    if isinstance(expected, dict):
        return (isinstance(actual, dict) and actual.keys() == expected.keys()
                and all(_compare_program(actual[key], value, atol) for key, value in expected.items()))
    return actual == expected


# Registered scores are bound to their contract even if a caller overrides
# the generic comparator for a stand-alone answer.
close = _compare_program
_REFERENCE_FIELDS = ('contract_id', 'contract_version')


def _template_reference(authority, question):
    """Read a consistent frozen binding and resolve execution for replay."""
    question = question or {}
    identity = authority.get('template_id') or question.get('template_id')
    bound = any(field in row for row in (authority, question) for field in _REFERENCE_FIELDS)
    if not identity and not bound and authority['scorer'] != 'environment':
        return None
    if not identity or (question.get('template_id') and question['template_id'] != identity):
        raise ValueError('Program scoring requires a matching template identity')
    from capabilities.task_catalog.registry import resolve_template

    reference = resolve_template(identity)
    if not reference.get('world_program'):
        raise ValueError('The selected contract has no executable world program')
    for row in (authority, question):
        if any(field in row for field in _REFERENCE_FIELDS) and any(
            row.get(field) != reference[field] for field in _REFERENCE_FIELDS
        ):
            raise ValueError('Program scoring requires the frozen registered contract version')
    return reference


def open_environment(authority, question):
    """Create the registered environment for per-step training or replay."""
    if authority['scorer'] != 'environment':
        raise ValueError('The item does not declare an interactive scorer')
    reference = _template_reference(authority, question)
    return _open_environment(authority, reference)


def _open_environment(authority, reference):
    capability, objective = reference['world_program'].split('.', 1)
    return environment(authority['scene'], capability, objective)


def _score_environment(authority, prediction, reference):
    env = _open_environment(authority, reference)
    try:
        for action in prediction:
            if env.step(action)['done']:
                break
    except (KeyError, ValueError, TypeError, StopIteration):
        return environment_outcome(env, parse_ok=False)
    return environment_outcome(env)


def environment_outcome(env, *, parse_ok=True):
    if not parse_ok:
        return {'success': False, 'score': 0., 'parse_ok': False, 'error': 'invalid_action'}
    success = env.success()
    return {'success': success, 'score': float(success), 'parse_ok': True,
            'error': None if success else 'environment_goal_incomplete',
            'environment_steps': len(env.trace)}


def score(authority, prediction, *, question=None):
    reference = _template_reference(authority, question)
    kind = authority['scorer']
    if kind == 'environment':
        return _score_environment(authority, prediction, reference)
    if isinstance(prediction,str):
        try:prediction=json.loads(prediction)
        except json.JSONDecodeError:return {'success':False,'score':0.,'parse_ok':False,'error':'invalid_json'}
    expected=authority['answer'];success=False
    if kind=='path':
        rule=authority['path_rule'];g=authority['path_graph']
        no_budget_route = (rule.get('budget') is not None and rule.get('optimal_cost') is not None
                           and rule['optimal_cost'] > rule['budget'])
        if expected is None or no_budget_route:success=prediction is None
        elif isinstance(prediction,list) and prediction and all(isinstance(node,str) for node in prediction):
            cost=path_cost(g,prediction,rule['feasible'])
            success=cost is not None and prediction[0]==rule['start'] and prediction[-1]==rule['goal'] and cost==rule['optimal_cost']
            success=success and (not rule.get('waypoint') or rule['waypoint'] in prediction)
            success=success and not any(n in prediction for n in rule.get('avoid',[]))
            success=success and (rule.get('budget') is None or cost<=rule['budget'])
    elif kind in ('plan', 'minimum_plan'):
        minimum = authority.get('minimum_actions')
        if kind == 'minimum_plan' and (type(minimum) is not int or not isinstance(expected, list)
                                       or minimum != len(expected)):
            raise ValueError('A minimum plan requires its frozen reference action count')
        if isinstance(prediction, list) and (minimum is None or len(prediction) == minimum):
            env = environment(authority['scene'], 'N22', authority['objective'])
            try:
                for action in prediction:
                    if env.success():
                        break
                    env.step(action)
                else:
                    success = env.success() and env.state['violations'] == 0
            except (KeyError, ValueError, TypeError, OverflowError):
                success = False
    elif kind=='constraints':
        if expected is None:success=prediction is None
        elif isinstance(prediction,dict) and set(prediction)==set(expected):
            success = all(type(x) is int for x in prediction.values())
            if success:success=all(prediction[a]<prediction[b] for a,relation,b in authority['facts'] if relation=='left_of')
    elif kind=='ordering':
        if expected is None:success=prediction is None
        elif (isinstance(prediction,list) and len(prediction)==len(expected)
              and all(isinstance(x,str) for x in prediction)
              and len(set(prediction))==len(prediction) and set(prediction)==set(expected)):
            positions={n:i for i,n in enumerate(prediction)}
            success=all(positions[a]<positions[b] for a,relation,b in authority['facts'] if relation=='left_of')
    else:
        compare = _compare_program if reference else close
        success = compare(prediction, expected, authority.get('tolerance', .08 if kind == 'numeric' else 0))
    return {'success':bool(success),'score':float(success),'parse_ok':True,'error':None if success else 'task_mismatch'}
