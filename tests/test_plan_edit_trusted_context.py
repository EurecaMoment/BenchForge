"""The workbench creates internal edit metadata; public tools cannot inject it."""
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from database.access import AccessScope
from server.plan_edit import save_edit
from service_access.access_scope import TrustedAccess, access_context
from service_access.input_policy import check_arguments
from storage.artifacts import write


class PlanEditTrustedContextTests(TestCase):
    def test_workbench_edit_uses_trusted_dispatch_and_public_injection_is_denied(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            session = 'test-session'
            folder = root / 'operations' / 'old'
            folder.mkdir(parents=True)
            original_assessment = {'summary': 'Navigation benchmark',
                'coverage': [{'template_id':'C77-T01','count':1,'selection_reason':'navigation'},
                             {'template_id':'C74-T01','count':2,'selection_reason':'history'}],
                'dataset': {'target_items': 3, 'seed': 42},
                'scenes': {'target_scene_count': 1}}
            selections = [{'template_ids':['C77-T01'],'count':1,'reason':'navigation'},
                          {'template_ids':['C74-T01'],'count':2,'reason':'history'}]
            steps = [{'id':'question_1','uses':'templates.produce','arguments':{'selections':[selections[0]]}},
                     {'id':'question_2','uses':'templates.produce','arguments':{'selections':[selections[1]]}},
                     {'id':'package_1','uses':'data.package','arguments':{'dataset':'$question_1.dataset'}},
                     {'id':'package_2','uses':'data.package','arguments':{'dataset':'$question_2.dataset'}}]
            prior = {'assessment':original_assessment,'pipeline_id':'data.capability',
                     'selections':selections,'inputs':{'selections':selections,'split':'dev'},
                     'steps':steps}
            write(folder/'plan.json',prior)
            write(folder/'request.json',{'context':{'session_id':session}})
            edited = deepcopy(original_assessment)
            edited['scenes']['target_scene_count'] = 3
            runtime = Mock()
            runtime.database_url = 'unused-test-database'
            runtime._call.return_value = {'state':'saved'}
            scope = AccessScope('test-host',session,'test-workspace','test-owner',1,1)
            with access_context(TrustedAccess(scope,str(root))), \
                    patch('server.plan_edit.current',return_value={'plan':str(folder/'plan.json')}), \
                    patch('server.plan_edit.Runtime',return_value=runtime), \
                    patch('database.config.database_context',side_effect=lambda _:nullcontext()):
                saved = save_edit(root,session,folder/'plan.json',edited)
                self.assertEqual(saved,{'state':'saved'})
                tool, args = runtime._call.call_args.args
                self.assertEqual(tool,'pipeline_plan')
                self.assertEqual(args['_plan_edit']['base_plan'],str(folder/'plan.json'))
                self.assertEqual(args['assessment']['scenes']['target_scene_count'],3)
                self.assertEqual(args['steps'],steps)
                from pipelines.benchmark.design.production_allocation import step_allocations
                step_allocations(args['steps'],args['selections'])
                self.assertEqual(runtime.workspace_id,scope.workspace_id)
                with self.assertRaisesRegex(PermissionError,'Internal tool context cannot be supplied'):
                    check_arguments({'_plan_edit':args['_plan_edit']})
