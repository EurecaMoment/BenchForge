"""Check admission, replay and independent review through the managed production runner."""
import heapq
import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from capabilities.evaluation.benchmark.delivery_quality import item_review
from capabilities.dataset_authoring.world_program import world_observation
from capabilities.scene_library.acceptance import accepted_scenes
from capabilities.scene_library.program_scenes import program_scene, program_sources
from capabilities.task_catalog.registry import generation_profiles, resolve_template
from capabilities.task_catalog.template_admission import planned_template_scope
from database.engine import engine_for
from pipelines.benchmark.design.planner import plan
from pipelines.benchmark.execution.runner import run
from pipelines.benchmark.execution import template_review
from server.operations_runtime import Runtime
from service_access.access_scope import TrustedAccess, access_context
from service_access.production_receipts import SceneReceipts
from storage.access_identity import register_session_workspace
from storage.artifacts import read
from tests.database_fixtures import use_postgres
from tests.test_benchmark_calibration_loop import assessment


def public_route(question):
    """Solve from the published observations alone, without the dataset's private oracle."""
    data, _ = json.JSONDecoder().raw_decode(question[question.index('{"directed"'):])
    graph = {visit['node']: visit['outgoing'] for visit in data['visits']}
    queue = [(0, [data['start']])]
    while queue:
        cost, path = heapq.heappop(queue)
        if path[-1] == data['goal']:
            return path
        for edge in graph[path[-1]]:
            if edge['open'] and edge['width'] >= data['body_width'] and edge['to'] not in path:
                heapq.heappush(queue, (cost + edge['cost'], path + [edge['to']]))
    return None


class ProgramProduction(TestCase):
    def test_new_world_measurements_require_held_out_replay_before_catalog_use(self):
        from capabilities.task_catalog.catalog_source import catalog_definitions

        engine = engine_for(use_postgres(self))
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        scope = register_session_workspace(engine, host_id='host', session_id='program',
                                           owner_id='author', root_path=root)
        review = {'candidate_key': 'planned', 'reviewers': ['blind', 'contract', 'holdout']}
        access = TrustedAccess(scope, str(root), template_key='test-only', template_review=review,
                               template_store=engine)
        self.enterContext(access_context(access))
        policy = {'execution_mode': 'production', 'enabled': True, 'enforce_realism': True}
        self.enterContext(patch('capabilities.scene_library.source_policy.load_policy', return_value=policy))
        # Replay the original held-out worlds by their actual simulator seeds.
        for parent, profile, seeds in [('N23.route', 'chain', [844424930132141, 844424930132143, 844424930132142, 844424930132144]),
                                       ('N27.utility', 'reliable', [844424930132138, 844424930132146, 844424930132143, 844424930132147])]:
            design = {'base_template_id': parent, 'title': 'Feasibility with altered door widths',
                      'prompt_template': 'Use {profile_id} at {difficulty} with seed {seed}.',
                      'measurement_gap': 'Feasibility near a traversal boundary',
                      'difficulty_controls': 'Vary route cost', 'rejection_rules': 'Ambiguous paths',
                      'evidence_requirements': 'Public door states and widths'}
            declaration = {'design': design, 'candidate_key': review['candidate_key']}
            tid = template_review.review_design(declaration)['template_id']
            with planned_template_scope([declaration], catalog_definitions()) as planned:
                self.assertEqual(resolve_template(tid)['world_program'], parent)
                recipes = [{'template_id': tid, 'profile_id': f'{parent}.{profile}.v1',
                            'seed': seed, 'difficulty': 1} for seed in seeds]
                sources = program_sources(recipes, planned)
                template = planned[tid]
            with self.assertRaisesRegex(ValueError, 'Unknown template'):
                resolve_template(tid)
            cases = ['boundary', 'control', 'changed', 'invariant']
            scenes = [program_scene(root, task, 0) for task in sources]
            rows = [dict(world_observation(template, scene), item_id=name, split='test')
                    for name, scene in zip(cases, scenes)]
            evidence = root / 'observations.jsonl'
            evidence.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            receipts = SceneReceipts('fixture', lambda *_: {'scenes': scenes})
            request = {**declaration, **review, 'evidence': str(evidence), 'cases': dict(zip(cases, cases)),
                       'blind_ids': cases[:1], 'holdout_ids': cases[1:]}
            with patch('service_access.production_receipts.SceneReceipts', return_value=receipts):
                packets = template_review.preview({**request, 'packets': True}, 'fixture')['items']
                items, answers = [], []
                for name, target in zip(cases, ['P4', 'P0', 'P3', 'P0']):
                    packet = packets[name]
                    self.assertNotIn('answer', packet)
                    items.append({'item_id': name, 'question': packet['question'], 'options': [],
                                  'attachments': [], 'case_binding': packet['case_binding']})
                    if template['protocol']['interaction_required']:
                        actions = [{'action': 'select', 'goal_node': target},
                                   {'action': 'move', 'destination': target}, {'action': 'finish'}]
                        self.assertTrue(template_review.play(packet, actions)['success'])
                        answer = {'actions': actions}
                        if name == 'control':
                            request['episode_controls'] = {'success': actions, 'failure': actions[:1],
                                                           'wrong_order': list(reversed(actions))}
                    else:
                        answer = {'answer': public_route(packet['question'])}
                    answers.append({'item_id': name, 'answer': answer})
                request.update(items=items, answers=answers)
                with self.assertRaisesRegex(ValueError, 'reviewed case inputs changed'):
                    template_review.admit({**request, 'items': [{**items[0], 'case_binding': ''}, *items[1:]]},
                                          'fixture')
                self.assertEqual(template_review.admit(request, 'fixture')['state'], 'approved')
            self.assertEqual(resolve_template(tid)['world_program'], parent)
            self.assertEqual(generation_profiles(template_ids=[tid]), generation_profiles(template_ids=[parent]))

    def test_workbench_quota_then_resume_only_the_requested_blind_reviews(self):
        engine = engine_for(use_postgres(self))
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        workspace = root / 'workspace'
        workspace.mkdir()
        scope = register_session_workspace(engine, host_id='host', session_id='program',
                                           owner_id='author', root_path=workspace)
        access = TrustedAccess(scope, str(workspace), template_key='test-only', template_store=engine)
        store = SimpleNamespace(root=root, repo=SimpleNamespace(engine=engine))

        def client(route, args, config):
            self.assertEqual(route, '/production/acceptance')
            return accepted_scenes(store, args['scene_sources'])

        config = {'artifacts': str(root), 'models': {}}
        policy = {'execution_mode': 'production', 'enabled': True, 'enforce_realism': True}
        receipts = SceneReceipts('fixture', client)
        tid = 'N23.route'
        draft = assessment(tid, 2)
        draft['scenes'].update(designs=[], target_scene_count=2, program_worlds=[{
            'template_id': tid, 'profile_id': 'N23.route.chain.v1', 'seed': 172, 'difficulty': 1, 'count': 2,
        }])
        draft['scoring']['metrics'][0].update(metric='world_replay', tolerance=0)
        request = {'objective': 'Integrate local visits to plan minimum cost routes',
                   'selections': [{'template_ids': [tid], 'count': 2, 'reason': 'Route planning'}],
                   'assessment': draft, 'inputs': {'purpose': 'evaluation', 'split': 'test',
                                                   'service_config': 'fixture'}}
        with (access_context(access),
              patch('pipelines.benchmark.execution.runner.load_policy', return_value=policy),
              patch('capabilities.dataset_authoring.production.SceneReceipts', return_value=receipts),
              patch('capabilities.dataset_authoring.production.load_policy', return_value=policy),
              patch('capabilities.scene_library.source_policy.load_policy', return_value=policy)):
            preview = plan({**request, 'validate_only': True, '_dsh_context': {'session_id': 'program'}},
                           workspace / 'operations' / 'check', config)
            self.assertEqual(preview['state'], 'validated')
            self.assertEqual(preview['scene_supply']['maximum'], 2)
            self.assertEqual(preview['item_supply']['per_template'][tid]['capture_requests'], [])
            planned = Runtime(workspace, config).call('pipeline_plan', request)
            arguments = {'plan': planned['plan'], '_workspace': str(workspace)}
            first = run(arguments, workspace / 'result', config, client)
            self.assertEqual(first['state'], 'needs_input')
            dataset = first['steps']['questions_1']['result']['dataset']
            package = first['steps']['package_1']['result']
            issues = read(package['item_quality'])['issues']
            self.assertEqual({issue['check'] for issue in issues}, {'independent_review'})
            for issue in issues:
                lookup = {'dataset': dataset, 'item_id': issue['item_id']}
                public = item_review(lookup)
                answer = public_route(public['item']['question'])
                result = {'status': 'answerable', 'answer': {'answer': answer}, 'findings': [],
                          'evidence': 'Shortest feasible route using the public edges, doors and body width.'}
                sealed = item_review({**lookup, 'public': public, 'reviewer': 'independent-graph-solver',
                                      'result': result}, seal=True)
                self.assertEqual(sealed['state'], 'reviewed')
            final = run({**arguments, 'run': first['run']}, workspace / 'result', config, client)
            self.assertEqual(final['state'], 'completed')
            self.assertEqual(final['steps']['questions_1']['result']['dataset'], dataset)
            delivered = final['steps']['package_1']['result']
            for key in ('public_bundle', 'authority_bundle'):
                with ZipFile(delivered[key]) as bundle:
                    self.assertTrue(bundle.namelist())
                    self.assertIsNone(bundle.testzip())
