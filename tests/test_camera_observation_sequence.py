"""Non-embodied history is native evidence, but cannot certify a physical route."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from capabilities.dataset_authoring.fixed_temporal import Trajectory
from capabilities.scene_library.camera_observation_sequence import (
    certified_observation_envelope, validate_native_sample,
)
from capabilities.scene_library.trajectory_collection import _plan


class CameraObservationSequenceTests(unittest.TestCase):
    camera = '/World/Scene/Scene/Cameras/View0'
    body = '/World/Scene/Scene/Objects/A'

    def plan(self):
        return {'task_id':'sf_fixture.scene0','revision':0,'camera_observation_sequence':True,
                'tracks':[{'camera_path':self.camera,'body_path':self.body}],
                'samples':[[{'path':self.camera,'translation':[0.,0.,1.5]}],
                           [{'path':self.camera,'translation':[1.,0.,1.5]}]],
                'capture':{'size':640,'spp':8,'render_mode':'hybrid'},
                'physics':{'steps':8,'dt':.02},
                'clearance':{'bounds':{'x':[-3.,3.],'y':[-3.,3.]},'margin_m':0.,'body_radius_m':0.,
                             'camera_radius_m':0.,'parked_paths':[],'static_obstacles':[]}}

    def test_accepts_pose_sequence_inside_hollow_room_without_physical_clearance(self):
        plan=self.plan()
        self.assertEqual(_plan(plan,validate_only=True),([self.camera],[self.body]))
        root=Path(self.enterContext(TemporaryDirectory()));(root/'capture').mkdir()
        (root/'program.json').write_text(json.dumps({'cameras':[{'position':[0.,0.,1.5]}]}))
        (root/'capture/evidence.json').write_text(json.dumps({'entities':{'A':{'world_aabb':{'min':[-1.,-1.,0.],'max':[1.,1.,1.]}},
              'room_shell':{'world_aabb':{'min':[-2.,-2.,0.],'max':[2.,2.,3.]}}}}))
        certified = certified_observation_envelope({'source_directory':str(root)},plan,'/World/Scene/')
        self.assertEqual(certified['authority'],'accepted-independent-camera-observation-poses')
        self.assertFalse(certified['physical_route_certified'])
        plan['samples'][1][0]['translation'] = [10.,0.,1.5]
        with self.assertRaisesRegex(ValueError,'accepted source envelope'):
            certified_observation_envelope({'source_directory':str(root)},plan,'/World/Scene/')
        plan['tracks'][0]['camera_path'] = '/World/Scene/Scene/Objects/A/Cameras/View0'
        with self.assertRaisesRegex(ValueError,'authored view'):
            certified_observation_envelope({'source_directory':str(root)},plan,'/World/Scene/')

    def test_rejects_body_transforms_actions_and_missing_images(self):
        plan=self.plan();plan['samples'][0].append({'path':self.body,'translation':[0.,0.,1.]})
        with self.assertRaisesRegex(ValueError,'Edit only the authored cameras'):
            _plan(plan,validate_only=True)
        plan=self.plan();plan['navigation']={}
        with self.assertRaisesRegex(ValueError,'exclude physical actions'):
            _plan(plan,validate_only=True)
        plan=self.plan();plan['capture']['indices']=[0]
        with self.assertRaisesRegex(ValueError,'Capture every'):
            _plan(plan,validate_only=True)
        plan=self.plan();plan['clearance']['body_radius_m']=.1
        with self.assertRaisesRegex(ValueError,'must not declare physical clearance'):
            _plan(plan,validate_only=True)

    def test_native_readout_must_match_requested_pose_and_exclude_commands(self):
        args={'op':'transform','path':self.camera,'translation':[1.,2.,3.],'rotation_deg':[0.,0.,0.]}
        jobs={'camera_edit':(None,{'changes':[args]}),'physics_step':(None,{'steps':1,'dt':.02}),
              'state_observation':(None,{}),'sensor_capture':(None,{})}
        sample={'frame':{},'camera_pose':[[1.,0.,0.,1.],[0.,1.,0.,2.],[0.,0.,1.,3.],[0.,0.,0.,1.]]}
        validate_native_sample(self.camera,jobs,sample,'/World/Scene/')
        jobs['physics_step'][1]['body_velocity']={'body_path':self.body}
        with self.assertRaisesRegex(ValueError,'physical command'):
            validate_native_sample(self.camera,jobs,sample,'/World/Scene/')
        del jobs['physics_step'][1]['body_velocity']
        sample['frame']['sensor_mount']={'carrier_path':self.body}
        with self.assertRaisesRegex(ValueError,'mounted camera'):
            validate_native_sample(self.camera,jobs,sample,'/World/Scene/')
        sample['frame']={};sample['camera_pose'][0][3]=4.
        with self.assertRaisesRegex(ValueError,'position differs'):
            validate_native_sample(self.camera,jobs,sample,'/World/Scene/')
        sample['camera_pose'][0][3]=1.; args['rotation_deg']=[0.,0.,45.]
        with self.assertRaisesRegex(ValueError,'orientation differs'):
            validate_native_sample(self.camera,jobs,sample,'/World/Scene/')

    def test_admission_rejects_short_history_and_physical_template_reuse(self):
        from capabilities.dataset_authoring.trajectory_evidence import validate_native_episode

        frames = [{'job_id':str(index),'view_id':'view_0'} for index in range(4)]
        episode = {'id':'episode','succeeded':True,'camera_observation_sequence':True,'samples':4,
                   'frames':frames,'first_step':1,'last_step':4,'dt':.02,'action':'record_trajectory','channels':{'rgb':4}}
        provenance = {'native_episode_id':'episode','retained_frames':[{'batch_id':'episode',**frame} for frame in frames]}
        with self.assertRaisesRegex(ValueError,'requires 6 public certified'):
            validate_native_episode({'template_id':'C76-T01','provenance':provenance}, {'native_episodes':[episode]})
        with self.assertRaisesRegex(ValueError,'cannot certify physical routes'):
            validate_native_episode({'template_id':'C57-T01','provenance':provenance}, {'native_episodes':[episode]})

    def test_independent_episodes_cannot_serve_physical_route_or_action_templates(self):
        root=Path(self.enterContext(TemporaryDirectory()));path=root/'episode.json'
        path.write_text(json.dumps({'schema':'benchforge.registered-native-trajectory/v1',
                                   'camera_observation_sequence':True,'trajectory':[]}))
        stat=path.stat();receipt={'native_episodes':[{'id':'episode','succeeded':True,'path':str(path),
              'version':[stat.st_size,stat.st_mtime_ns],'dt':.02}]}
        for template in ('C15-T01','C16-T01','C56-T01','C57-T01','C77-T01'):
            with self.assertRaisesRegex(ValueError,'cannot certify physical routes'):
                Trajectory({'template_id':template,'provenance':{'native_episode_id':'episode'}},receipt)


if __name__=='__main__':unittest.main()
