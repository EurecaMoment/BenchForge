"""Exercise decision changes across repeated submissions and alternative evidence."""
import json

from capabilities.benchmark_design.stages import awaits_job
from pipelines.benchmark.design.production_steps import bind_production_steps
from pipelines.benchmark.execution.decision_policy import track_repair_progress
from pipelines.benchmark.execution.recovery_tasks import readiness_tasks
from pipelines.benchmark.execution.s4_revisions import _pin_relative_files
from tests.test_slot_evidence_revisions import allocation


def test_sync_receipts_do_not_wait_for_external_job_states():
    steps = [{'id': 'accepted', 'uses': 'scene.acceptance', 'await_terminal': True},
             {'id': 'collect', 'uses': 'collection.validate', 'await_terminal': True,
              'arguments': {'scene_sources': '$accepted.scene_sources'}},
             {'id': 'author', 'uses': 'templates.produce', 'await_terminal': True,
              'arguments': {'evidence': '$collect.evidence'}},
             {'id': 'package', 'uses': 'data.package', 'await_terminal': True,
              'arguments': {'dataset': '$author.dataset'}}]
    assert not any(awaits_job(row) for row in steps)
    assert not any('await_terminal' in row for row in bind_production_steps(steps))
    assert awaits_job({'uses': 'benchforge.capture', 'await_terminal': True})


def test_slot_history_survives_reorder_and_alternative_premises():
    author = {'id': 'draft', 'uses': 'templates.produce', 'arguments': {'evidence': '$collect.evidence'}}
    plan = {'steps': [{'id': 'scene', 'uses': 'scene.acceptance'},
                      {'id': 'collect', 'uses': 'collection.validate'}, author],
            'inputs': {}, 'evidence_supply': {'custom': {'minimum_views': 2}}}
    scenes = [{'task_id': key, 'revision': 1} for key in ('used', 'second', 'third')]
    state = {'contract_rev': 1, 'steps': {
        'scene': {'state': 'completed', 'result': {'scene_sources': scenes}},
        'collect': {'state': 'completed', 'result': {'used_scene_sources': scenes[:1]}}}}
    offers = []
    for i, premise in enumerate(['a', 'a', 'a', 'b', 'a', 'a']):
        link = {'template_id': 'custom', 'record': i + 1, 'evidence_id': premise,
                'evidence_row_id': 'view', 'admitted': False}
        rejected = {'state': 'needs_input', 'stage': 'S4', 'slot_reservations': {'target': link},
                    'shortfall': {'custom': 1}, 'issues': [
                        {**link, 'slot_id': 'target', 'check': 'oracle_replay', 'issue': 'bad measurement'}]}
        track_repair_progress(state, author, rejected, plan=plan)
        state['steps']['draft'] = {'state': 'needs_input', 'result': rejected}
        if i == 3:
            assert 'repair_stalled' not in rejected
        if i in (2, 4):
            task, = readiness_tasks(plan, state)
            assert task['completion']['source_replacement']['step'] == 'collect'
            offers.append(task['scope']['suggested_source'])
            assert task['completion']['source_actions'][0]['arguments'] == offers[-1]
    assert offers == scenes[1:]
    assert rejected['repair_stalled']['outcome'] == 'route_exhausted'
    assert readiness_tasks(plan, state) == []
    key, = state['repair_attempts']['draft']['obligations']
    assert json.loads(key)[1] == 'target'
    assert state['repair_attempts']['draft']['obligations'][key]['total'] == 6


def test_quota_only_rejection_charges_certified_premises_and_remembers_prior_attempts():
    plan, _ = allocation(1)
    author = plan['steps'][0]
    plan['steps'].insert(0, {'id': 'collect', 'uses': 'collection.validate'})
    plan['evidence_supply'] = {'route': {'minimum_views': 1}}
    state = {'steps': {}}
    outcomes = []
    for evidence in ['a', 'a', 'a', 'b', 'a']:
        row = {'template_id': 'route', 'evidence_row_id': 'row', 'evidence_id': evidence}
        source = {'measurement_feasibility': {'rows': [row]}, 'evidence': evidence}
        state['steps']['collect'] = {'state': 'completed', 'result': source}
        rejected = {'state': 'needs_input', 'stage': 'S4', 'accepted_collection': evidence,
                    'shortfall': {'route': 1}, 'issues': [{'check': 'instance_quota', 'template_id': 'route'}]}
        track_repair_progress(state, author, rejected, plan=plan)
        outcomes.append(rejected.get('repair_stalled', {}).get('outcome'))
    assert outcomes == [None, None, 'alternative_available', None, 'route_exhausted']
    attempt, = state['repair_attempts']['questions']['obligations'].values()
    assert sorted(row['total'] for row in attempt['routes'].values()) == [1, 4]


def test_authorized_manifest_fallback_does_not_inherit_sibling_assets(tmp_path):
    dataset = tmp_path / 'dataset'
    edit = tmp_path / 'edit'
    edit.mkdir()
    (dataset / 'assets').mkdir(parents=True)
    names = ['assets/mine.json', 'assets/sibling.json']
    for name in names:
        (dataset / name).write_text('{}')
    revised = _pin_relative_files({'assets': names}, edit, tmp_path,
                                  public={'assets': names[:1]}, dataset=dataset)
    assert revised['assets'] == [str(dataset / names[0]), str(edit / names[1])]
    (edit / 'assets').mkdir()
    (edit / names[0]).write_text('updated')
    new = _pin_relative_files({'assets': names}, edit, tmp_path,
                              public={'assets': names[:1]}, dataset=dataset)
    assert new['assets'][0] == str(edit / names[0])
