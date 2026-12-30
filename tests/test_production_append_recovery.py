"""Recovery applies only to an approved selector-only append of the same production."""
from copy import deepcopy
from unittest.mock import patch

from pipelines.benchmark.execution.run_identity import resume_superseded_contract
from storage.artifacts import write


def test_resume_legacy_selector_append_keeps_existing_allocation(tmp_path):
    previous = str(tmp_path / 'first.json')
    operation = tmp_path / 'operations' / 'validated'
    operation.mkdir(parents=True)
    path = str(operation / 'plan.json')
    settings = {'execution_mode': 'production', 'quantity_contract': 'minimum'}
    context = {'session_id': 'session', 'production_request_seq': 8,
               'production_request_action': 'append', 'production_request_settings': settings}
    selection = {'selection_path': 'permitted', 'allow_new_scenes': False,
                 'selected_scenes': [{'id': 'scene', 'revision': 0}]}
    rows = [{'template_ids': ['C27-T03'], 'count': 4}]
    plan = {'pipeline_id': 'data.capability', 'production_contract': 'benchforge.production-stages/v1',
            'assessment': {'annotations': {'require_native_episode': True}},
            'requirement_contract': {'quantity': {'mode': 'minimum'}},
            'steps': [], 'selections': rows,
            'inputs': {**settings, 'selections': rows, 'scene_selection': selection,
                       'target_items': 4, 'seed': 5, 'purpose': 'evaluation'}}
    candidate = {'pipeline_id': plan['pipeline_id'], 'selections': rows,
                 'review_revision': {'base_plan': previous, 'kind': 'user_edit',
                                     'user_request_action': 'append', 'user_request_seq': 8},
                 'user_production_request_seq': 8,
                 'steps': [{'uses': 'templates.produce', 'arguments': {'evidence': '$inputs.evidence'}},
                           {'uses': 'data.package', 'arguments': {'dataset': '$questions.dataset'}}],
                 'inputs': {**deepcopy(plan['inputs']), 'scene_selection_path': 'permitted'}}
    candidate['inputs']['scene_selection']['selected_scenes'].append({'id': 'extra', 'revision': 0})
    review = {'stage': 'S1', 'can_continue': True, 'artifact': path}
    active = {'plan': path, 'previous': previous, 'pending': False, 'version': 3}
    args = {'_workspace': tmp_path, '_dsh_context': context}

    def attempt(change=None, **updates):
        value = deepcopy(candidate)
        if change:
            change(value)
        write(path, value)
        state = {'state': 'plan_superseded', 'source_plan': previous, 'active_plan': path,
                 'steps': {'questions': {'state': 'completed'}}}
        with patch('pipelines.benchmark.design.plan_versions.current', return_value=active), \
                patch('storage.stage_reviews.read_current', return_value=review), \
                patch('pipelines.benchmark.design.plan_versions.activate') as activate:
            resume_superseded_contract({**args, **updates}, plan, state)
        assert state['steps']['questions']['state'] == 'completed'
        return activate, state

    for change in (lambda p: p['inputs'].update(target_items=6),
                   lambda p: p['inputs'].update(purpose='training'),
                   lambda p: p['inputs']['scene_selection']['selected_scenes'].pop(0),
                   lambda p: p.update(assessment={'annotations': {'require_robot_locomotion': True}}),
                   lambda p: p.update(edit_revision={'changes': ['coverage']})):
        attempt(change)[0].assert_not_called()
    attempt(_dsh_context={**context, 'production_request_seq': 9})[0].assert_not_called()
    with patch.dict(active, pending=True):
        attempt()[0].assert_not_called()
    with patch.dict(review, can_continue=False):
        attempt()[0].assert_not_called()
    activate, state = attempt()
    activate.assert_called_once_with(tmp_path, 'session', previous, expected=path)
    assert state['state'] == 'needs_input'
    assert state['recovered_append']['request_seq'] == 8

    legacy = {'session_id': 'session'}
    review['review_id'] = 3
    attempt(_dsh_context=legacy)[0].assert_not_called()
    write(operation / 'request.json', {'tool': 'pipeline_plan', 'context': context})
    write(operation / 'result.json', {'state': 'planned', 'plan': path, 'stage_review': review})
    attempt(_dsh_context=legacy)[0].assert_called_once()
    attempt(_dsh_context={'session_id': 'other'})[0].assert_not_called()
    attempt(_dsh_context={**context, 'production_request_seq': 9})[0].assert_not_called()
    with patch.dict(review, review_id=4):
        attempt(_dsh_context=legacy)[0].assert_not_called()
    with patch.dict(active, pending=True):
        attempt(_dsh_context=legacy)[0].assert_not_called()
    attempt(lambda p: p['inputs'].update(purpose='training'), _dsh_context=legacy)[0].assert_not_called()
