"""Source review binds the workbench, frozen submission and native capture together."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from capabilities.scene_authoring.program_submission import handoff_receipt
from database.access import AccessScope
from pipelines.scene_production import source_provenance as source
from service_access.access_scope import TrustedAccess, access_context


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding='utf-8')


class SceneSourceEvidenceTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.project = self.root / 'workspace'
        session = 'session-test'
        self.access = TrustedAccess(AccessScope('host', session, 'ws', 'owner', 1, 1), str(self.project))
        self.selection = self.project / 'scene-library' / 'selections' / (session + '.json')
        self.plan = self.project / 'operations' / 'plan1' / 'plan.json'
        self.saved = {'schema':'benchforge.scene-selection/v1', 'session_id':session,
                      'version':1, 'selected':[], 'allow_new_scenes':True}
        write(self.selection, self.saved)
        constraint = {'schema':self.saved['schema'], 'selection_path':str(self.selection), 'version':1,
                      'selected_scenes':[], 'allow_new_scenes':True}
        self.design = {'id':'room'}
        self.plan_doc = {'inputs':{'scene_selection':constraint}, 'assessment':{'scenes':{
            'selection_path':str(self.selection), 'selection_version':1, 'selected_scenes':[], 'allow_new_scenes':True,
            'designs':[self.design]}}}
        write(self.plan, self.plan_doc)
        stat = self.plan.stat()
        self.brief = {**self.design, 'plan_version':[stat.st_size, stat.st_mtime_ns], 'plan_path':str(self.plan)}
        self.task = {'id':'sf_job.scene0', 'run_id':'sf_job', 'unit':{'revision':0, 'intent':{}, 'capture_token':'token'}}
        self.program = {'scene_id':'test', 'objects':[{'id':'floor', 'kind':'box'}], 'cameras':[{}],
                        'provenance':{'sources':[{'kind':'scene_plan', 'path':str(self.plan), 'scene_design_id':'room'}]}}
        self.submission = {'source_path':str(self.project/'program.json'), 'program':self.program, 'authority':'submitted'}
        self.task['unit']['submitted_program'] = self.submission
        self.report = {'token':'token', 'status':'captured'}
        self.evidence = {'token':'token', 'origin':'isaac_native', 'entities':{'floor':{}}}
        self.directory = self.root / self.task['id'] / 'revision_0'
        self.capture_files()
        engine = create_engine('sqlite://')
        stack.callback(engine.dispose)
        with engine.begin() as connection:
            for query in [
                'CREATE TABLE operations (id TEXT, artifact TEXT, tool TEXT, state TEXT, workspace_id TEXT, session_id TEXT)',
                'CREATE TABLE runs (id TEXT, created_at TEXT)',
                'CREATE TABLE events (run_id TEXT, work_item_id TEXT, event TEXT, payload JSON)']:
                connection.exec_driver_sql(query)
            connection.exec_driver_sql('INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?)',
                                       ('plan1',str(self.plan.parent),'pipeline_plan','completed','ws',session))
            connection.exec_driver_sql('INSERT INTO runs VALUES (?, ?)', ('sf_job',str(self.selection.stat().st_mtime+1)))
            connection.exec_driver_sql('INSERT INTO events VALUES (?, ?, ?, ?)', ('sf_job',self.task['id'],
                                        'benchforge.capture_committed',json.dumps({'report':self.report})))
        self.store = SimpleNamespace(root=self.root, repo=SimpleNamespace(engine=engine))
        self.owner = stack.enter_context(patch.object(source, 'task_access', return_value=self.access))
        if os.name == 'nt':
            # Production uses Linux descriptor-relative opens. Keep the actual fixture bytes on Windows.
            def read_file(path, **unused):
                p = Path(path)
                stat = p.stat()
                return p.read_bytes(), [stat.st_size, stat.st_mtime_ns]
            stack.enter_context(patch.object(source, 'read_owned_resource', side_effect=read_file))

    def capture_files(self):
        write(self.directory/'submitted_program.json', self.program)
        write(self.directory/'program_handoff.json', handoff_receipt(self.submission, self.program, 0))
        write(self.directory/'capture/program.json', self.program)
        write(self.directory/'scene_admission.json', {'scene_brief':self.brief})

    def verify(self):
        return source.capture_source_evidence(self.store, self.task, self.directory, self.program,
                                              self.report, self.evidence, self.brief)

    def test_incomplete_plan_selection_uses_only_the_original_authenticated_snapshot(self):
        constraint = self.plan_doc['inputs']['scene_selection']
        del constraint['schema'], constraint['version']
        write(self.plan, self.plan_doc)
        # Keep the timestamp relation explicit on coarse filesystems.
        later = self.selection.stat().st_mtime_ns + 1_000_000
        os.utime(self.plan, ns=(later, later))
        stat = self.plan.stat()
        self.brief['plan_version'] = [stat.st_size, stat.st_mtime_ns]
        with access_context(self.access):
            frozen = source.freeze_submission_selection(self.brief, self.program)
            self.assertEqual((frozen['status'], frozen['selection_version']), ('verified', 1))
            write(self.selection, {**self.saved, 'version': 2})
            os.utime(self.selection, ns=(later + 1_000_000, later + 1_000_000))
            invalid = source.freeze_submission_selection(self.brief, self.program)
            self.assertEqual(invalid['status'], 'conflict')

    def test_existing_capture_recovers_from_service_and_session_not_program_claims(self):
        result = self.verify()
        self.assertEqual((result['status'], result['source_kind'], result['selected_scene_count']),
                         ('verified', 'new_scene', 0))
        self.assertEqual(result['executed_object_kinds'], ['box'])
        self.program['provenance']['sources'].append({'kind':'scene_selection', 'path':str(self.selection),
            'version':1, 'selected_scenes':[], 'allow_new_scenes':False})
        self.capture_files()
        self.assertEqual(self.verify()['status'], 'conflict')

    def test_relocated_selection_reads_only_exact_current_session_record(self):
        previous = self.root / 'previous-checkout' / 'scene-library' / 'selections' / self.selection.name
        self.plan_doc['inputs']['scene_selection']['selection_path'] = str(previous)
        self.plan_doc['assessment']['scenes']['selection_path'] = str(previous)
        write(self.plan,self.plan_doc)
        stat = self.plan.stat()
        self.brief['plan_version'] = [stat.st_size,stat.st_mtime_ns]
        with access_context(self.access):
            frozen = source.freeze_submission_selection(self.brief,self.program)
        self.assertEqual(frozen['status'],'verified')
        self.assertEqual(frozen['selection_path'],str(self.selection))
        self.assertEqual(frozen['declared_selection_path'],str(previous))
        write(self.selection,{**self.saved,'allow_new_scenes':False})
        with access_context(self.access):
            self.assertEqual(source.freeze_submission_selection(self.brief,self.program)['status'],'conflict')
        write(self.selection,self.saved)
        foreign=previous.with_name('another-session.json')
        self.plan_doc['inputs']['scene_selection']['selection_path']=str(foreign)
        self.plan_doc['assessment']['scenes']['selection_path']=str(foreign)
        write(self.plan,self.plan_doc);stat=self.plan.stat();self.brief['plan_version']=[stat.st_size,stat.st_mtime_ns]
        with access_context(self.access):
            self.assertEqual(source.freeze_submission_selection(self.brief,self.program)['status'],'conflict')

    def test_future_submission_survives_workbench_edit_historical_guess_does_not(self):
        with access_context(self.access):
            self.submission['workbench_selection'] = source.freeze_submission_selection(self.brief, self.program)
        write(self.selection, {**self.saved, 'version':2, 'allow_new_scenes':False})
        self.assertEqual(self.verify()['status'], 'verified')
        self.submission.pop('workbench_selection')
        self.assertEqual(self.verify()['status'], 'unverified')

    def test_same_scene_refinement_retains_verified_selection_after_workbench_edit(self):
        prior = self.verify()
        retained = ('program.json',)
        write(self.directory / 'program.json', self.program)
        write(self.directory / 'capture/report.json', self.report)
        write(self.directory / 'capture/evidence.json', self.evidence)
        versions = {name: [path.stat().st_size, path.stat().st_mtime_ns]
                    for name in (*retained, 'capture/report.json', 'capture/evidence.json')
                    for path in [self.directory / name]}
        write(self.directory / 'scene_acceptance.json', {
            'scene_source_receipt': prior, 'scene_id': self.program['scene_id'],
            'capture_token': self.report['token'], 'evidence_versions': versions,
        })
        write(self.selection, {**self.saved, 'version': 2, 'allow_new_scenes': False})
        with access_context(self.access), patch.object(
                source, 'read_owned_resource', side_effect=lambda path, **kwargs: (
                    Path(path).read_bytes(), [Path(path).stat().st_size, Path(path).stat().st_mtime_ns])):
            verified = source.freeze_submission_selection(
                self.brief, self.program, root=self.root, prior_scene_directory=self.directory)
            self.assertEqual((verified['status'], verified['selection_version']), ('verified', 1))
            unverified = source.freeze_submission_selection(self.brief, self.program)
            self.assertEqual(unverified['status'], 'unverified')
            unrelated = source.freeze_submission_selection(
                self.brief, {**self.program, 'scene_id': 'other'},
                root=self.root, prior_scene_directory=self.directory)
            self.assertEqual(unrelated['status'], 'conflict')

    def test_conflicting_capture_and_foreign_plan_operation_fail_closed(self):
        self.evidence['token'] = 'another-capture'
        self.assertEqual(self.verify()['status'], 'conflict')
        self.evidence['token'] = 'token'
        with self.store.repo.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE operations SET session_id='session-other'")
        self.assertEqual(self.verify()['status'], 'conflict')

    def test_unscoped_plan_avoids_any_database_check(self):
        write(self.plan, {'assessment':{'scenes':{'designs':[self.design]}}})
        self.assertEqual(self.verify()['status'], 'not_applicable')
        self.owner.assert_not_called()

    def test_conflicting_workbench_selection_is_rejected_at_submission(self):
        from pipelines.scene_production.preflight import read_capture_submission
        self.program['provenance']['sources'].append({'kind':'scene_selection', 'path':str(self.selection),
            'version':2, 'selected_scenes':[], 'allow_new_scenes':True})
        validated = {**self.submission, 'preflight':{'scene_brief':self.brief}}
        with access_context(self.access), patch('pipelines.scene_production.preflight.read_program_submission',
                                               return_value=validated):
            with self.assertRaisesRegex(ValueError, 'source admission failed: .* conflicts with the workbench'):
                read_capture_submission(self.root, str(self.project/'program.json'))

    def test_original_scene_and_only_actual_scene_sources_bind_to_lineage(self):
        prior = self.root / 'sf_prior.scene0' / 'revision_0'
        self.brief['previous_capture_directory'] = str(prior)
        sources = self.program['provenance']['sources']
        sources.extend([{'kind':'original_scene','task_id':'sf_prior.scene0','revision':0},
                        {'kind':'generated_asset','task_id':'sf_mesh.scene0'}])
        self.assertEqual(source._origins(self.task['unit'], self.program, self.brief, self.root), {('sf_prior.scene0', 0)})
        sources[-2]['task_id'] = 'sf_other.scene0'
        with self.assertRaisesRegex(source.SourceConflict, 'origin differs'):
            source._origins(self.task['unit'], self.program, self.brief, self.root)
