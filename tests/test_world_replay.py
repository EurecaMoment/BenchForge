"""Frozen program scoring, feedback replay and counterfactual admission."""
from contextlib import nullcontext
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from capabilities.dataset_authoring.answer_contracts import AnswerContractError, validate_answer
from capabilities.dataset_authoring.answer_scoring import score
from capabilities.dataset_authoring.world_program import world_observation, world_spec, world_task
from capabilities.dataset_authoring.world_replay import world_answer, world_interaction, world_preserves
from capabilities.evaluation.benchmark.delivery_quality import (
    QualityWorkRequired, check_control_trial, preflight_counterfactuals,
)
from capabilities.evaluation.benchmark.protocol_scores import interaction_step
from capabilities.task_catalog.registry import catalog_definitions, contract_reference, generation_profiles


TEMPLATES = {t['id']: t for t in catalog_definitions() if t.get('world_program')}


def _item(template_id, *, profile_id=None, seed=45):
    template = TEMPLATES[template_id]
    if profile_id is None:
        profile_id = generation_profiles(template_ids=[template_id])[0]['id']
    parameters = {'profile_id': profile_id, 'seed': seed, 'difficulty': 1}
    gold = {'item_id': 'q', 'template_id': template_id, **contract_reference(template_id),
            'scorer_id': 'world_replay', 'oracle_version': 'world.v1', 'parameters': parameters,
            'answer': world_answer(template, parameters)}
    return template, gold


def test_avoidance_and_goal_controls_cannot_be_satisfied_by_degenerate_routes():
    from capabilities.dataset_authoring.world_replay import world_control_trials

    for tid, profile in [('N23.avoid_node', 'ring'), ('N27.prerequisite_goal', 'reordered_goals')]:
        template, gold = _item(tid, profile_id=f'{tid}.{profile}.v1')
        public, authority = world_task(template, gold['parameters'])
        if 'path_rule' in authority:
            assert not set(authority['path_rule']['avoid']) & {public['inputs']['start'], public['inputs']['goal']}
        trials = list(world_control_trials(gold, template))
        assert {role for role, _, _ in trials} == {'changed', 'invariant'}
        for role, _, control in trials:
            assert world_preserves(gold, template, control) == (role == 'invariant')


@pytest.mark.parametrize('template_id', ['N03.shape', 'N21.consistent', 'N21.constraint_solution'])
def test_world_result_preserves_json_types_and_recomputes_frozen_gold(template_id):
    template, gold = _item(template_id)
    assert score(gold, gold['answer'], template)['success']
    actual = gold['answer']['answer']
    substitute = int(actual) if isinstance(actual, bool) else json.dumps(actual)
    wrong = {'answer': substitute}
    assert not score(gold, wrong, template)['success']
    with pytest.raises(ValueError, match='replayed reference'):
        score({**gold, 'answer': wrong}, wrong, template)
    with pytest.raises(ValueError, match='profile'):
        world_answer(template, {**gold['parameters'], 'profile_id': 'N01.distance.scatter.v1'})
    for malformed in ({}, {'answer': float('inf')}, {'answer': 1, 'other': 2}, {'answer': (1, 2)}):
        with pytest.raises(AnswerContractError):
            validate_answer(template, malformed)


def test_frozen_world_accepts_an_alternative_optimal_route():
    for profile in ('N23.route.diamond.v1', 'N23.route.integrated_map.diamond.v1'):
        template, gold = _item('N23.route', profile_id=profile, seed=23)
        assert gold['answer']['answer'] == ['P0', 'P1', 'P3']
        assert score(gold, {'answer': ['P0', 'P2', 'P3']}, template)['success']
        assert not score(gold, {'answer': ['P0', 'P3']}, template)['success']


@pytest.mark.parametrize('template_id', ['N24.recover_rotation', 'N25.replan', 'N26.identify', 'N27.utility'])
def test_public_world_feedback_and_final_scoring_replay_the_same_episode(template_id):
    template, gold = _item(template_id)
    published = world_interaction(template, gold['parameters'])
    assert set(published) == {'protocol', 'initial_observation', 'max_actions'}
    actions = gold['answer']['answer']
    assert 0 < len(actions) <= published['max_actions']
    assert interaction_step(gold, template, [])['observation'] == published['initial_observation']
    prefix = interaction_step(gold, template, actions[:1])
    assert prefix['steps'] == 1
    assert prefix == interaction_step(gold, template, actions[:1])
    assert interaction_step(gold, template, actions)['success']
    assert score(gold, {'answer': actions}, template)['success']
    assert not score(gold, {'answer': actions[:-1]}, template)['success']
    with pytest.raises(AnswerContractError, match='terminal'):
        score(gold, {'answer': [*actions, actions[0]]}, template)
    with pytest.raises(AnswerContractError):
        interaction_step(gold, template, ['move'])


@pytest.mark.parametrize('template_id', ['N01.distance', 'N12.direction_fact', 'N23.route',
                                         'N24.insert', 'N25.replan', 'N26.identify', 'N27.utility'])
def test_world_controls_replay_across_s4_s5_and_reject_modified_source(tmp_path, template_id):
    template, gold = _item(template_id)
    parameters = gold['parameters']
    public, _ = world_task(template, parameters, tmp_path / 'media')
    receipt = {'authority': 'production-service-task-record', 'state': 'accepted', 'task_id': 'world',
               'revision': 1, 'world_program': template['world_program'], 'world_parameters': parameters,
               'world_media': public['images'], 'source_directory': str(tmp_path)}
    receipts = SimpleNamespace(for_record=lambda record: receipt)
    row = world_observation(template, receipt)
    gold['quality_input'] = {'record': row, 'base': str(tmp_path)}
    question = {'item_id': 'q', 'template_id': template_id}
    frozen = deepcopy(gold)
    result = preflight_counterfactuals([question], {'q': gold}, TEMPLATES, receipts, None, None)
    assert not result['issues']
    saved = json.loads(json.dumps(result))
    pair = saved['pairs']['q']
    projections = saved['projections']['q']
    assert set(projections) == {'changed', 'invariant'}

    def check():
        return check_control_trial(gold, template, pair, dict.fromkeys(pair, tmp_path), projections,
                                   receipts=receipts, policy=None, config=None)

    assert tmp_path / 'program.json' in check()
    assert gold == frozen
    changed = projections['changed']
    projections['changed'] = ['changed', 'world_intervention', projections['invariant'][2]]
    with pytest.raises(QualityWorkRequired, match='expected effect') as invalid:
        check()
    assert invalid.value.required == ['changed']
    assert invalid.value.verified_roles == ['invariant']
    projections['changed'] = changed
    invariant = pair.pop('invariant')
    with pytest.raises(QualityWorkRequired) as partial:
        check()
    assert partial.value.required == ['invariant']
    assert partial.value.verified_roles == ['changed']
    pair['invariant'] = invariant
    pair['changed']['provenance']['revision'] += 1
    with pytest.raises(QualityWorkRequired, match='frozen world'):
        check()
    with pytest.raises(ValueError, match='registered'):
        world_preserves(gold, template, {'factor': 'seed', 'option': 1})
    with pytest.raises(ValueError, match='registered'):
        world_preserves(gold, template, {'factor': 'budget', 'option': False})


def test_unobservable_world_change_cannot_be_an_invariant():
    template, gold = _item('N01.distance')
    # Adding an unregistered field or replaying the unmodified baseline is invalid.
    with pytest.raises(ValueError, match='public observation'):
        world_preserves(gold, template, None)
    with pytest.raises(ValueError, match='registered'):
        world_preserves(gold, template, {'factor': 'distractor.color', 'option': 0, 'answer': 7})


@pytest.mark.parametrize('template_id', ['N24.recover_rotation', 'N25.replan', 'N26.identify', 'N27.utility'])
def test_blind_review_plays_public_prefixes_and_seals_the_frozen_world(tmp_path, monkeypatch, template_id):
    from capabilities.evaluation.benchmark import delivery_quality as quality
    from pipelines.benchmark.execution.template_review import play
    from storage.artifacts import jsonl, write

    template, gold = _item(template_id)
    parameters = gold['parameters']
    public, _ = world_task(template, parameters)
    question = {'item_id': 'q', 'template_id': template_id, 'output_kind': template['output_kind'],
                'output_schema': template['output_schema'], 'question_presentation': world_spec(public, parameters),
                'interaction': world_interaction(template, parameters), 'media': [], 'assets': []}
    gold.update(source_provenance={'derivation': {'inputs': parameters}})
    write(tmp_path / 'quality_report.json', {'execution_mode': 'production'})
    write(tmp_path / 'protocols.json', {'templates': [template]})
    jsonl(tmp_path / 'questions.jsonl', [question])
    jsonl(tmp_path / 'authority.jsonl', [gold])
    # Use local files in place of managed Linux descriptors, retaining the real
    # public packet, independent handoff and receipt verification.
    scope = SimpleNamespace(session_id='parent', workspace_id='workspace')
    access = SimpleNamespace(template_key='fixture', root_path=tmp_path, scope=scope)
    monkeypatch.setattr(quality, 'workspace_path', Path)
    monkeypatch.setattr(quality, 'current_access', lambda: access)
    monkeypatch.setattr(quality, 'file_lock', lambda key: nullcontext())
    monkeypatch.setattr(quality, 'open_write', lambda root, key: (root / key).open('wb'))
    monkeypatch.setattr(quality, 'read_bytes', lambda root, key, limit: (root / key).read_bytes())
    (tmp_path / quality.REVIEW_FOLDER).mkdir(parents=True)
    request = {'dataset': str(tmp_path), 'item_id': 'q'}
    packet = quality.item_review(request)
    controller = packet.pop('_episode_packet')
    assert set(controller) == {'template', 'parameters'}
    assert 'profile_id' not in json.dumps(packet)
    assert play(controller, [])['observation'] == question['interaction']['initial_observation']
    actions = gold['answer']['answer']
    assert play(controller, actions)['state'] == 'completed'
    with pytest.raises(ValueError, match='single full action prefix'):
        play(controller, [], prefixes=[actions])
    if template_id == 'N26.identify':
        # The private answer cannot be recovered by probing terminal guesses.
        other = [*actions[:-1], {'action': 'answer', 'hypothesis': -1}]
        assert play(controller, actions) == play(controller, other)
        assert not quality.review_agrees(gold, {'answer': other}, template)
    result = {'status': 'answerable', 'answer': gold['answer'], 'findings': [], 'evidence': 'Observed feedback.'}
    submitted = {**request, 'public': packet, 'reviewer': 'independent', 'result': result}
    assert quality.item_review(submitted, seal=True)['state'] == 'reviewed'
    proof = quality.review_receipt(tmp_path, question, None, gold)
    assert quality.review_agrees(gold, proof['result']['answer'], template)
    result['answer'] = {'actions': actions}
    with pytest.raises(quality.ReviewFormatError):
        quality.item_review(submitted, seal=True)
