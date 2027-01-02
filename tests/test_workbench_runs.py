"""Workbench run snapshots share the runner's PostgreSQL authority and scope."""

from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock
import unittest

from database.engine import engine_for
from pipelines.benchmark.execution.documents import RunDocuments
from service_access.access_scope import TrustedAccess, access_context
from storage.access_identity import register_session_workspace, revoke_scope
from storage.pipeline_queries import query_pipeline_runs, latest_production_execution
from tests.database_fixtures import use_postgres


class WorkbenchSessionRunTests(unittest.TestCase):
    def test_delegated_session_uses_its_registered_bare_uuid(self):
        from storage.scene_jobs.workbench_queries import recent_session_runs

        child = '729d217a-c0af-4ca8-8c6e-89deb541eb11'
        connection = MagicMock()
        recent_session_runs(connection, {'session_id': 'session-parent', 'related_session_ids': [child, child]})
        statement, parameters = connection.execute.call_args.args
        self.assertEqual(parameters, {'ids': ['session-parent', child]})
        self.assertIn('r.session_id IN', str(statement))
        self.assertIn('r.session_id IS NULL', str(statement))
        with self.assertRaisesRegex(ValueError, 'Invalid DSH session ID'):
            recent_session_runs(connection, {'session_id': 'session-parent', 'related_session_ids': [child + ':']})


class WorkbenchRunQueryTests(unittest.TestCase):
    def test_latest_execution_uses_registered_database_state_and_retains_completion(self):
        """Continuation queries ignore nested runs and file tampering, and do not retrieve earlier failure records after complete termination."""
        access = self.scopes['a']; root = Path(access.root_path)
        run = root / 'operations/production/pipeline_run'
        plan = {'production_contract': 'benchforge.production-stages/v1',
                'stage_review_key': str(run.parent / 'plan.json'),
                'steps': [{'id': 'scene', 'uses': 'scene.acceptance'}]}
        with access_context(access):
            docs = RunDocuments(run)
            docs.save('plan.json', plan)
            docs.save('state.json', {'state': 'needs_evidence', 'run_path': str(run),
                                    'steps': {'scene': {'state': 'needs_evidence'}}})
            nested = RunDocuments(run / 'nested')
            nested.save('plan.json', {'steps': []})
            nested.save('state.json', {'state': 'running'})
        result = latest_production_execution(root, 'session-a')
        self.assertEqual(result['run'], str(run))
        self.assertEqual(result['state']['state'], 'needs_evidence')
        (run / 'state.json').write_text('{"state":"completed"}', encoding='utf8')
        self.assertEqual(latest_production_execution(root, 'session-a')['state']['state'], 'needs_evidence')
        with access_context(access):
            docs.save('state.json', {'state': 'completed', 'run_path': str(run), 'steps': {}})
        self.assertEqual(latest_production_execution(root, 'session-a')['state']['state'], 'completed')
        self.assertIsNone(latest_production_execution(self.scopes['b'].root_path, 'session-b'))
        revoke_scope(self.engine, access.scope)
        self.assertIsNone(latest_production_execution(root, 'session-a'))

    def setUp(self):
        """Prepare an isolated database and two registered session workspaces for each use case."""
        self.database_url = use_postgres(self)
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.engine = engine_for(self.database_url)
        self.scopes = {}
        for name in ('a', 'b'):
            root = self.root / name
            root.mkdir()
            scope = register_session_workspace(self.engine, host_id='host-test', session_id='session-' + name,
                owner_id='owner-test', root_path=str(root))
            self.scopes[name] = TrustedAccess(scope, str(root))

    def save_run(self, name, *, state='running'):
        """Write runs through the real executor document interface, ensuring queries and execution tests share the same authoritative record."""
        access = self.scopes[name]
        directory = Path(access.root_path) / 'operations/run/pipeline_run'
        directory.mkdir(parents=True)
        with access_context(access):
            documents = RunDocuments(directory)
            documents.save('plan.json', {'steps': [{'id': 'collect', 'uses': 'collection.validate'}]})
            documents.save('state.json', {'state': state, 'steps': {'collect': {'state': 'running'}}})
        return directory

    def test_scene_progress_uses_current_plan_acceptance_without_catalog_registration(self):
        """Equivalent bindings retain accepted designs, and substantive changes invalidate only their scene."""
        from pipelines.benchmark.progress.production_observer import current_production_progress
        from storage.plan_versions import activate

        access = self.scopes['a']
        root = Path(access.root_path)
        session = 'session-a'
        path = root / 'plan.json'
        run = root / 'operations' / 'review' / 'pipeline_run'
        targets = [{'id': 'desk', 'scene_id': 'desk-room'}, {'id': 'hall', 'scene_id': 'hall-room'}]
        plan = {'schema': 'benchforge.pipeline/v1', 'version': 1,
                'production_contract': 'benchforge.production-stages/v1', 'stage_review_key': str(path),
                'assessment': {'scenes': {'target_scene_count': 2, 'designs': targets}},
                'steps': [{'id': 'accepted', 'uses': 'scene.acceptance'}]}
        path.write_text(json.dumps(plan))
        activate(root, session, path)
        config = {'artifacts': str(root / 'runtime')}

        def accepted(target):
            return {'state': 'accepted', 'authority': 'production-service-task-record',
                    'scene_design': target, 'scene_id': target['scene_id'], 'revision': 0,
                    'run_id': 'sf_' + target['id'], 'task_id': 'sf_' + target['id'] + '.scene0'}

        def record(rows, state):
            with access_context(access):
                docs = RunDocuments(run)
                docs.save('plan.json', plan)
                receipt = {'schema': 'benchforge.scene-stage/v1', 'stage': 'S2', 'state': state, 'scenes': rows}
                docs.save('state.json', {'state': state, 'run_path': str(run),
                          'steps': {'accepted': {'state': state, 'result': receipt}}})

        def progress():
            return current_production_progress(config, root, session)['current_collection']

        record([accepted(targets[0]), dict(accepted(targets[1]), authority='preview')], 'needs_evidence')
        partial = progress()
        self.assertEqual(partial['accepted'], 1)
        self.assertEqual([row['state'] for row in partial['rows']], ['completed', 'waiting'])
        record([accepted(target) for target in targets], 'completed')
        self.assertTrue(progress()['complete'])
        record([dict(accepted(target), physical_id='same-scene') for target in targets], 'completed')
        self.assertEqual(progress()['accepted'], 1)
        self.assertFalse(progress()['complete'])
        record([accepted(target) for target in targets], 'completed')
        revised = dict(plan, inputs={'scene_sources': []})
        path.write_text(json.dumps(revised))
        activate(root, session, path)
        self.assertEqual(progress()['accepted'], 2)
        revised['assessment'] = deepcopy(plan['assessment'])
        revised['assessment']['scenes']['designs'][0]['scene_id'] = 'different-room'
        path.write_text(json.dumps(revised))
        activate(root, session, path)
        self.assertEqual(progress()['accepted'], 1)
        self.assertFalse(progress()['complete'])


    def test_scene_progress_compares_frozen_designs_across_chunked_plan_revisions(self):
        """Large and legacy plans preserve the same semantic evidence as formal S2 validation."""
        from sqlalchemy import update
        from database.schema import pipeline_documents
        from storage.plan_versions import activate
        from pipelines.benchmark.progress.production_observer import current_production_progress

        access = self.scopes['a']
        root, session = Path(access.root_path), access.scope.session_id
        path, run = root / 'plan.json', root / 'operations/review/pipeline_run'
        designs = [
            {'id': 'desk', 'scene_id': 'desk-room', 'object_roles': [
                {'object_id': 'desk', 'role': 'workstation'}, {'object_id': 'chair', 'role': 'seat'}]},
            {'id': 'hall', 'scene_id': 'hall-room'},
        ]
        plan = {'schema': 'benchforge.pipeline/v1', 'version': 1,
                'production_contract': 'benchforge.production-stages/v1', 'stage_review_key': str(path),
                'assessment': {'scenes': {'target_scene_count': 2, 'designs': designs}},
                'inputs': {'large': 'x' * (9 * 1024 * 1024)},
                'steps': [{'id': 'accepted', 'uses': 'scene.acceptance'}]}
        captured = [{'state': 'accepted', 'authority': 'production-service-task-record',
                     'scene_design': design, 'scene_id': design['scene_id'], 'revision': 0,
                     'task_id': 'sf_' + design['id'] + '.scene0', 'run_id': 'sf_' + design['id']}
                    for design in designs]
        # The current plan is deliberately small; the authoritative archived plan is chunked.
        current = {key: deepcopy(value) for key, value in plan.items() if key != 'inputs'}

        def revise(value):
            path.write_text(json.dumps(value))
            activate(root, session, path)

        def progress():
            return current_production_progress({'artifacts': str(root / 'runtime')}, root, session)['current_collection']

        revise(current)
        with access_context(access):
            documents = RunDocuments(run)
            documents.save('plan.json', plan)
            documents.save('state.json', {'state': 'completed', 'run_path': str(run), 'steps': {
                'accepted': {'state': 'completed', 'result': {
                    'schema': 'benchforge.scene-stage/v1', 'state': 'completed', 'stage': 'S2',
                    'scenes': captured}}}})
        self.assertEqual(progress()['accepted'], 2)
        equivalent = deepcopy(current)
        equivalent['assessment']['scenes']['designs'][0].update(summary='Improved description', artifact='draft-v2.js')
        equivalent['assessment']['scenes']['designs'][0]['object_roles'].reverse()
        revise(equivalent)
        self.assertEqual(progress()['accepted'], 2)

        # Simulate the pre-upgrade compact plan, which omitted design snapshots.
        with self.engine.begin() as connection:
            connection.execute(update(pipeline_documents).where(
                pipeline_documents.c.workspace_id == access.scope.workspace_id,
                pipeline_documents.c.session_id == session,
                pipeline_documents.c.name == 'plan.json',
            ).values(document=pipeline_documents.c.document.op('-')('scene_designs')))
        self.assertEqual(progress()['accepted'], 2)
        for change in ('scene', 'required_object'):
            with self.subTest(change=change):
                revised = deepcopy(equivalent)
                design = revised['assessment']['scenes']['designs'][0]
                if change == 'scene':
                    design['scene_id'] = 'another-factory'
                else:
                    design['object_roles'].append({'object_id': 'new-target', 'role': 'required'})
                revise(revised)
                self.assertEqual(progress()['accepted'], 1)
                self.assertFalse(progress()['complete'])

        # A large design array must not evict the queryable production identity.
        revise(equivalent)
        oversized_designs = deepcopy(plan)
        oversized_designs['inputs'] = {}
        oversized_designs['assessment']['scenes']['designs'][0]['summary'] = 'x' * (9 * 1024 * 1024)
        with access_context(access):
            documents.save('plan.json', oversized_designs)
            self.assertEqual(documents.load('plan.json'), oversized_designs)
        archived = latest_production_execution(root, session, plan_key=str(path))
        self.assertEqual(archived['plan_key'], str(path))
        self.assertEqual(len(archived['scene_designs']), 2)
        self.assertEqual(progress()['accepted'], 2)

    def test_selected_revision_remains_accepted_without_a_design_snapshot(self):
        """Explicitly selected immutable scene revisions use their task/version identity."""
        from storage.plan_versions import activate
        from pipelines.benchmark.progress.production_observer import current_production_progress

        access = self.scopes['a']
        root, session = Path(access.root_path), access.scope.session_id
        path, run = root / 'plan.json', root / 'operations/review/pipeline_run'
        plan = {'schema': 'benchforge.pipeline/v1', 'version': 1,
                'production_contract': 'benchforge.production-stages/v1', 'stage_review_key': str(path),
                'assessment': {'scenes': {'target_scene_count': 1, 'designs': [],
                    'selected_scenes': [{'task_id': 'sf_shared.scene0', 'revision': 2}]}},
                'steps': [{'id': 'accepted', 'uses': 'scene.acceptance'}]}
        path.write_text(json.dumps(plan))
        activate(root, session, path)
        with access_context(access):
            documents = RunDocuments(run)
            documents.save('plan.json', plan)
            documents.save('state.json', {'state': 'completed', 'run_path': str(run), 'steps': {
                'accepted': {'state': 'completed', 'result': {
                    'schema': 'benchforge.scene-stage/v1', 'state': 'completed', 'stage': 'S2',
                    'scenes': [{'state': 'accepted', 'authority': 'production-service-task-record',
                                'task_id': 'sf_shared.scene0', 'run_id': 'sf_shared', 'revision': 2}]}}}})
        result = current_production_progress({'artifacts': str(root / 'runtime')}, root, session)['current_collection']
        self.assertEqual(result['accepted'], 1)
        self.assertTrue(result['complete'])

    def test_database_state_survives_modified_and_missing_file_projections(self):
        """After tampering with completion status and deleting plan copies, right-column queries still return plans and progress saved by the executor."""
        directory = self.save_run('a')
        (directory / 'state.json').write_text(json.dumps({'state': 'completed'}), encoding='utf-8')
        (directory / 'plan.json').unlink()
        rows = query_pipeline_runs(self.scopes['a'].root_path, [str(directory), str(directory)],
            sessions=['session-a'], database_url=self.database_url)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['state']['state'], 'running')
        self.assertEqual(rows[0]['plan']['steps'][0]['id'], 'collect')
        self.assertEqual(rows[0]['authority'], 'postgresql')
        self.assertEqual(rows[0]['revisions'], {'plan': 1, 'state': 1})
        self.assertTrue(rows[0]['updated_at'])

    def test_foreign_unregistered_and_revoked_runs_do_not_fall_back_to_files(self):
        """Other sessions, revoked workspaces, and file-only forged runs cannot constitute trusted states."""
        directory = self.save_run('a')
        root = self.scopes['a'].root_path
        self.assertEqual(query_pipeline_runs(root, [str(directory)], sessions=['session-b'],
            database_url=self.database_url), [])
        fabricated = Path(root) / 'forged'
        fabricated.mkdir()
        (fabricated / 'state.json').write_text('{"state":"completed"}', encoding='utf-8')
        self.assertEqual(query_pipeline_runs(root, [str(fabricated)], sessions=['session-a'],
            database_url=self.database_url), [])
        revoke_scope(self.engine, self.scopes['a'].scope)
        self.assertEqual(query_pipeline_runs(root, [str(directory)], sessions=['session-a'],
            database_url=self.database_url), [])

    def test_query_bounds_workspace_and_requires_a_session_or_explicit_history(self):
        """Preserve workspace boundaries during batch reads; do not implicitly expand empty sessions to historical queries."""
        directory = self.save_run('a')
        other = self.save_run('b', state='completed')
        root = self.scopes['a'].root_path
        with self.assertRaises(PermissionError):
            query_pipeline_runs(root, [str(other)], sessions=['session-a'], database_url=self.database_url)
        self.assertEqual(query_pipeline_runs(root, [str(directory)], database_url=self.database_url), [])
        self.assertEqual(len(query_pipeline_runs(root, [str(directory)], history=True,
            database_url=self.database_url)), 1)

    def test_same_path_on_two_hosts_is_ambiguous_even_in_history_mode(self):
        """Different hosts using the same absolute directory reject ownership guessing; historical modes cannot merge reads."""
        directory = self.save_run('a')
        root = self.scopes['a'].root_path
        foreign = register_session_workspace(self.engine, host_id='other-host', session_id='session-foreign',
            owner_id='other-owner', root_path=root)
        with access_context(TrustedAccess(foreign, root)):
            documents = RunDocuments(directory)
            documents.save('state.json', {'state': 'foreign-secret', 'steps': {}})
        for query_scope in ({'sessions': ['session-a']}, {'history': True}):
            with self.subTest(query_scope=query_scope), self.assertRaises(PermissionError):
                query_pipeline_runs(root, [str(directory)], database_url=self.database_url, **query_scope)

    def test_large_documents_are_projected_in_sql_for_one_batch(self):
        """Three valid large states exceed the old buffer limit; the batch returns only stage fields, while single details retain the full body."""
        access = self.scopes['a']
        payload = 'x' * (6 * 1024 * 1024)
        runs = []
        with access_context(access):
            for index in range(3):
                directory = Path(access.root_path) / f'operations/run-{index}/pipeline_run'
                directory.mkdir(parents=True)
                documents = RunDocuments(directory)
                documents.save('plan.json', {'inputs': {'large_input': payload}, 'steps': [
                    {'id': 'collect', 'uses': 'collection.validate', 'review_stage': 'S3',
                     'arguments': {'run_id': '$capture.run_id', 'large_input': 'irrelevant'}}]})
                documents.save('state.json', {'state': 'running', 'step': 'collect',
                    'source_plan': str(directory.parent / 'plan.json'),
                    'decision': {'state_rev': 37, 'contract_rev': 2, 'next_action': 'dispatch',
                                 'recovery_work': {'tasks': ['private detail']}},
                    'steps': {
                    'collect': {'state': 'completed', 'result': {
                        'large_output': payload, 'schema': 'benchforge.collection-stage/v1',
                        'state': 'completed', 'required_items': 3,
                        'collection': {'records': 3, 'scenes': 1}, 'annotations': {'items': 3},
                        'dataset': str(directory / 'dataset'),
                        'steps': {'child': {'result': {'dataset': str(directory / 'child')}}}}}}})
                runs.append(str(directory))
        rows = query_pipeline_runs(access.root_path, runs, sessions=['session-a'],
            database_url=self.database_url, view='summary')
        self.assertEqual(len(rows), 3)
        self.assertLess(len(json.dumps(rows)), 20_000)
        for row in rows:
            self.assertNotIn('inputs', row['plan'])
            self.assertEqual(row['state']['source_plan'], str(Path(row['run']).parent / 'plan.json'))
            self.assertEqual(row['state']['decision'], {
                'state_rev': 37, 'contract_rev': 2, 'next_action': 'dispatch'})
            self.assertEqual(row['plan']['steps'][0]['arguments'], {'run_id': '$capture.run_id'})
            result = row['state']['steps']['collect']['result']
            self.assertNotIn('large_output', result)
            self.assertEqual(result['collection']['records'], 3)
            self.assertEqual(result['annotations']['items'], 3)
            self.assertIn('dataset', result['steps']['child']['result'])
        detail = query_pipeline_runs(access.root_path, runs[:1], sessions=['session-a'],
            database_url=self.database_url, view='detail')[0]
        self.assertEqual(detail['state']['steps']['collect']['result']['large_output'], payload)
        with self.assertRaises(ValueError):
            query_pipeline_runs(access.root_path, runs, sessions=['session-a'],
                database_url=self.database_url, view='detail')
