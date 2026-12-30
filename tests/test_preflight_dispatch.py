import pytest

from pipelines.benchmark.design.production_steps import validate_production_steps
from pipelines.benchmark.execution.recovery_tasks import readiness_tasks


def test_budget_counts_compiled_graph_not_simultaneous_workers():
    steps = [
        {'id': 'a', 'uses': 'scene.acceptance'},
        {'id': 's', 'uses': 'collection.validate', 'arguments': {'scene_sources': '$a.scene_sources'}},
        {'id': 'q', 'uses': 'templates.produce', 'arguments': {'evidence': '$s.evidence'}},
        {'id': 'p', 'uses': 'data.package', 'arguments': {'dataset': '$q.dataset'}},
    ]
    with pytest.raises(ValueError, match='4 required dispatches'):
        validate_production_steps(steps, budget={'attempts': 2})
    validate_production_steps(steps, budget={'concurrency': 1, 'attempts': 4})
    validate_production_steps(steps)


def test_early_controls_parallel_to_independent_review_expire_at_package_receipt():
    step = {'id': 'p', 'uses': 'data.package', 'arguments': {'dataset': '$q.dataset'}}
    plan = {'steps': [step]}
    issue = {'check': 'template_controls', 'item_id': 'base', 'required': ['changed', 'invariant']}
    source = {'item_ids': ['base'], 'counterfactual_preflight': {'issues': [issue]}}
    review = {'state': 'needs_input', 'review_preflight': True}
    state = {'steps': {'q': {'state': 'completed', 'result': source}, 'p': {'result': review}}}
    task, = readiness_tasks(plan, state)
    assert task['operation'] == 'supply_counterfactuals'
    assert task['scope']['required_controls'] == {'base': ['changed', 'invariant']}
    state['bindings'] = {'question_quality_controls': {'base': 'trial.json'}}
    assert not readiness_tasks(plan, state)
    state['bindings'] = {}
    review.pop('review_preflight')
    assert not readiness_tasks(plan, state)
