"""Independent regression cases for the third-round task quality findings."""
from ast import literal_eval
from collections import Counter
from copy import deepcopy

import pytest

from capabilities.dataset_authoring.adapters import generate, oracle
from capabilities.dataset_authoring.spatial.generation import make_item
from capabilities.dataset_authoring.spatial.task_generators.geometry import relation
from capabilities.dataset_authoring.spatial.task_generators.graph import shortest
from capabilities.dataset_authoring.spatial.task_generators.motion import task as motion_task
from capabilities.dataset_authoring.spatial.answer_scoring import score
from capabilities.task_catalog.benchmark import catalog_definitions
from capabilities.task_catalog.composed_templates import composed_candidate
from capabilities.task_catalog.registry import profile_templates
from pipelines.benchmark.execution.template_review import validate_boolean_omissions


def test_critical_steps_reject_identity_and_unrelated_omission():
    base = next(row for row in catalog_definitions() if row['id'] == 'C01-T01')
    def step(name, op, *args):
        return {'id': name, 'op': op, 'args': list(args)}
    def program(*steps):
        return {'schema': 'benchforge.template-program/v1', 'steps': list(steps),
                'result': {'value': steps[-1]['id']}}
    distance = step('distance', 'distance_m', {'parameter': 'a'}, {'parameter': 'b'})
    answer = step('within', 'lte', {'step': 'distance'}, {'parameter': 'radius'})
    reduced = step('guess', 'lte', {'value': 1}, {'parameter': 'radius'})
    shortcut = {'id': 'omit_distance', 'omits': ['distance'], 'description': 'Use a fixed proxy.',
                'program': program(reduced)}
    design = {
        'schema': 'benchforge.template-proposal/v2', 'base_template_id': base['id'],
        **dict.fromkeys(['title', 'measurement_gap', 'evidence_requirements',
                        'difficulty_controls', 'rejection_rules'], 'Distance to given target'),
        'prompt_template': 'Is {a} at most {radius} from {b}?',
        'parameters': [{'name': name, 'type': kind, 'domain_or_binding': 'public binding'}
                       for name,kind in [('a', 'vector3'), ('b', 'vector3'), ('radius', 'number')]],
        'output_kind': 'boolean', 'output_schema': {'value': 'boolean'},
        'program': program(distance, answer),
        'reasoning_contract': {'schema': 'benchforge.reasoning-contract/v1',
                               'critical_steps': ['distance'], 'required_reasoning': ['spatial_relation'],
                               'shortcuts': [shortcut]},
    }
    assert composed_candidate(base, design)['reasoning_profile']['critical_step_count'] == 1
    hidden = {**design, 'prompt_template': 'Is {a} near {b}?'}
    with pytest.raises(ValueError, match='visible in the public question: radius'):
        composed_candidate(base, hidden)
    padded = deepcopy(design)
    padded['program'] = program(distance, answer, step('pad', 'or', {'step': 'within'}, {'value': False}))
    padded['reasoning_contract']['critical_steps'].append('pad')
    with pytest.raises(ValueError, match='Identity'):
        composed_candidate(base, padded)
    shortcut['program'] = program(step('wrong_order', 'lte', {'parameter': 'radius'}, {'value': 0}))
    with pytest.raises(ValueError, match='within the original answer'):
        composed_candidate(base, design)


def test_boolean_omissions_need_both_independent_error_directions():
    gold = {'yes': {'answer': {'value': True}}, 'no': {'answer': {'value': False}}}
    proofs = {'yes': [{'id': 'omit', 'answer': {'value': False}}],
              'no': [{'id': 'omit', 'answer': {'value': True}}]}
    validate_boolean_omissions(gold, proofs, ['yes', 'no'])
    with pytest.raises(ValueError, match='positive case'):
        validate_boolean_omissions(gold, proofs, ['yes'])


@pytest.mark.parametrize('height', [1, 1e-6, 1e-12])
def test_downward_flight_time_retains_sign_and_residual(height):
    speed, gravity = 1e10, 9.8
    result = oracle('C44-T02', {'height': height, 'v0': speed, 'gravity': gravity})
    seconds = result['value']
    assert seconds > 0
    assert speed*seconds + .5*gravity*seconds**2 == pytest.approx(height, abs=0, rel=1e-14)
    with pytest.raises(ValueError):
        oracle('C44-T02', {'height': height, 'v0': -speed, 'gravity': gravity})


@pytest.mark.parametrize('variant', [1, 2, 3])
def test_area_label_and_shape_majorities_on_held_out_seeds(variant, tmp_path):
    labels, special, side = Counter(), Counter(), Counter()
    for seed in range(93200, 93328):
        sample = generate(f'P001-T0{variant}', seed, tmp_path)
        winning = sample['oracle']['label']
        regions = sample['source']['regions']
        assert winning in regions
        labels[winning] += 1
        is_special = winning == sample['parameters']['A']
        special[is_special] += 1
        side[min(point[0] for point in regions[winning]['boundary']) < 300] += 1
    assert all(max(counts.values()) <= .65*128 for counts in (labels, special, side))


def test_direction_reversal_survives_stationary_frames():
    scene = {'motion': {'positions': [[0, 0], [1, 0], [1, 0], [0, 0]],
                        'times': [0, 1, 3, 4]}}
    assert motion_task(scene, 'N14', 'reverse')['answer'] is True
    assert motion_task(scene, 'N14', 'event')['answer'] == 'reverse'
    scene['motion']['positions'][-1] = [2, 0]
    assert motion_task(scene, 'N14', 'reverse')['answer'] is False
    assert motion_task(scene, 'N14', 'event')['answer'] == 'stop_start'


def test_manipulation_public_feedback_and_action_contract():
    template = next(t for t in profile_templates() if t['id'] == 'N22.remove_redundancy.delayed_feedback.v1')
    for seed in range(300, 310):
        public, truth = make_item(template, seed, 1, 'regression')
        if any(action['action'] == 'wait' for action in truth['answer']):
            break
    else:
        pytest.fail('A delayed rotation case is required for this regression')
    assert public['inputs']['rotation_feedback'] == 'delayed_wait_required'
    assert public['inputs']['action_failures'] == 'none'
    assert score(truth, truth['answer'])['success']
    assert not score(truth, public['inputs']['proposed_plan'])['success']
    equivalent = deepcopy(truth['answer'])
    next(a for a in equivalent if a['action'] == 'rotate')['degrees'] += 360
    assert score(truth, equivalent)['success']
    detour = truth['answer'][:-1] + [{'action': 'move', 'destination': loc} for loc in ['home', 'slot']] + truth['answer'][-1:]
    assert not score(truth, detour)['success']
    no_wait = [a for a in truth['answer'] if a['action'] != 'wait']
    assert not score(truth, no_wait)['success']
    for invalid in (None, len(detour), True):
        with pytest.raises(ValueError, match='frozen reference action count'):
            score({**truth, 'minimum_actions': invalid}, truth['answer'])


def test_constraint_solutions_require_integer_coordinates_and_respect_all_horizontal_facts():
    template = next(t for t in profile_templates() if t['query'] == 'constraint_solution')
    _, truth = make_item(template, 101, 1, 'regression')
    translated = {name: value - 7 for name, value in truth['answer'].items()}
    assert score(truth, translated)['success']
    assert not score(truth, {key: value + .5 for key, value in translated.items()})['success']
    assert not score(truth, {key: -value for key, value in translated.items()})['success']
    first = next(iter(truth['answer']))
    assert not score(truth, {**truth['answer'], first: False})['success']


def test_manipulation_validation_requires_more_than_rotate():
    template = next(t for t in profile_templates() if t['id'] == 'N22.valid_plan.reliable.v1')
    matches = Counter()
    for seed in range(310, 410):
        public, truth = make_item(template, seed, 1, 'regression')
        names = {a['action'] for a in public['inputs']['proposed_plan']}
        for name in ('rotate', 'inspect'):
            matches[name] += (name in names) == truth['answer']
    assert all(20 < count < 80 for count in matches.values())


def test_box_correction_cannot_be_inverted_with_fixed_edge_offsets():
    template = next(t for t in profile_templates() if t['id'] == 'N11.correction.scatter.v1')
    recovered = 0
    for seed in range(410, 510):
        public, truth = make_item(template, seed, 1, 'regression')
        guess = literal_eval(public['question'].split('actual one: ')[1].split('].')[0] + ']')
        fixed_inverse = [value - (.3 if i%2 == 0 else -.4) for i,value in enumerate(guess)]
        recovered += score(truth, fixed_inverse)['success']
    assert recovered < 10


def test_replan_requires_feasible_strict_detour_across_profiles():
    examples = [row for row in profile_templates() if row['id'].startswith('N23.replan.')]
    for template in examples:
        for seed in range(400, 410):
            public, truth = make_item(template, seed, 1, 'regression')
            g = deepcopy(public['inputs']['map'])
            a,b = public['inputs']['closure']
            next(edge for edge in g['edges'] if (edge['a'], edge['b']) == (a,b))['open'] = True
            original, cost = shortest(g)
            assert cost < truth['path_rule']['optimal_cost']
            assert score(truth, truth['answer'])['success']
            assert not score(truth, original)['success']


@pytest.mark.parametrize(('x', 'expected'), [(1.5, 'overlap'), (2, 'touch'), (2.01, 'disjoint')])
def test_topology_is_invariant_under_uniform_scaling(x, expected):
    for scale in [1, 1e-5, 1e5]:
        a = {'position': [scale, scale], 'size': [2*scale, 2*scale]}
        b = {'position': [(1+x)*scale, scale], 'size': [2*scale, 2*scale]}
        assert relation(a,b) == expected


def test_historical_zero_budget_route_scores_as_unreachable():
    graph = {'start': 'a', 'goal': 'b', 'nodes': ['a', 'b'], 'directed': False, 'body_width': 1,
             'edges': [{'a': 'a', 'b': 'b', 'width': 1, 'open': True, 'cost': 1}]}
    authority = {'scorer': 'path', 'answer': ['a', 'b'], 'path_graph': graph,
                 'path_rule': {'start': 'a', 'goal': 'b', 'budget': 0, 'feasible': True, 'optimal_cost': 1}}
    assert score(authority, None)['success']
    assert not score(authority, ['a', 'b'])['success']
    authority['path_rule']['budget'] = 1
    assert score(authority, ['a', 'b'])['success']
