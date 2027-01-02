"""Split grouped worlds before producing task variants and public media."""
from capabilities.dataset_authoring.spatial.conditions import CONDITIONS, apply_condition

import json
import random
from collections import Counter
from collections import defaultdict
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from storage.json_io import write_json
from capabilities.task_catalog.registry import contract_reference, generation_profiles, profile_templates
from capabilities.dataset_authoring.spatial.answer_scoring import score
from capabilities.dataset_authoring.dataset_bank import publish_bank
from storage.dataset_partitions import assign_partitions
from service_access.access_scope import current_access
from capabilities.dataset_authoring.spatial.scenes import create_scene
from capabilities.dataset_authoring.spatial.scenes import render
from capabilities.dataset_authoring.spatial.task_generators.geometry import task as geometry_task
from capabilities.dataset_authoring.spatial.task_generators.motion import task as motion_task
from capabilities.dataset_authoring.spatial.task_generators.motion import observed_scenes
from capabilities.dataset_authoring.spatial.task_generators.reasoning import task as reasoning_task
from capabilities.dataset_authoring.spatial.task_generators.graph import task as graph_task
from capabilities.dataset_authoring.spatial.environments import environment
from capabilities.dataset_authoring.spatial.environments import demonstration

PARTITIONS=('train','curriculum_dev','selection_dev','sealed_test')


# Dispatch geometry, motion, graph, and interaction tasks by capability ID, constructing corresponding private answers or demonstrations.
def build_task(scene,template):
    nid=template['primary_capabilities'][0];op=template['query']
    if nid in ['N04','N05','N09','N14','N18']:spec=motion_task(scene,nid,op)
    elif nid in ['N15','N16','N19','N20','N21']:spec=reasoning_task(scene,nid,op)
    elif nid in ('N17', 'N23'):
        spec = graph_task(scene, nid, op, evidence_variant=template.get('evidence_variant'))
    elif nid in ['N24','N25','N26','N27']:
        env=environment(scene,nid,op);demo=demonstration(env)
        spec={'question':'Complete this interactive objective using observations and action feedback. Return one JSON action at a time.',
              'inputs':demo['initial_observation'],'answer':None,'scorer':'environment','demonstration':demo}
    elif nid=='N22':
        nominal = deepcopy(scene)
        nominal['episode']['failure'] = None
        proposal_seed = scene.get('proposal_seed', scene['seed'])
        rng = random.Random(f'{proposal_seed}:N22:proposal')
        if rng.randrange(2):
            nominal['episode']['part_angle'] = nominal['episode']['slot_angle']
        if 'control_part_angle' in scene:
            nominal['episode']['part_angle'] = scene['control_part_angle']
        env = environment(nominal,nid,'insert')
        demo = demonstration(env)
        actions = [row['action'] for row in demo['trajectory']]
        index = rng.randrange(len(actions))
        if actions[index]['action'] == 'wait':
            index -= 1
        end = index+1
        if actions[index]['action']=='rotate' and actions[end]['action']=='wait':
            end += 1
        incomplete = actions[:index] + actions[end:]
        initially_aligned = env.spec['part_angle'] % env.spec['symmetry'] == env.spec['slot_angle'] % env.spec['symmetry']
        alignment = 'aligned' if initially_aligned else 'unaligned'
        proposed = list(incomplete if rng.randrange(2) else actions)
        if rng.randrange(2):
            safe_positions = [i for i, action in enumerate(proposed) if action['action'] != 'wait']
            proposed.insert(rng.choice(safe_positions), {'action':'inspect'})
        trial=environment(nominal,nid,'insert')
        for action in proposed:trial.step(action)
        valid=trial.success() and trial.state['violations']==0
        progress=proposal_seed%min(4,len(actions));partial=environment(nominal,nid,'insert')
        for action in actions[:progress]:partial.step(action)
        action_name=['grasp','rotate','insert','release'][proposal_seed%4]
        preconditions={'grasp':['at_part','not_holding'],'rotate':['holding'],'insert':['holding','at_slot','aligned','container_open','support_clear'],'release':['holding','aligned','at_destination','inserted_or_placed']}
        effects={'grasp':{'holding':True},'rotate':{'angle_changed':True},'insert':{'inserted':True},'release':{'holding':False,'released':True}}
        if nominal['episode']['profile'] == 'delayed_feedback':
            for required in preconditions.values():
                required.append('no_pending_rotation')
            effects['rotate'] = {'rotation_pending': True}
        values={'plan':('Return a valid action sequence reaching insertion and release.',actions,'plan'),
            'shortest_plan':('Return a minimum-action valid insertion-and-release sequence.',actions,'minimum_plan'),
            'repair_plan':('The proposed plan is incomplete. Return a repaired insertion-and-release plan.',actions,'plan'),
            'remove_redundancy':('Remove unnecessary actions. Return a minimum-action valid insertion-and-release plan.',actions,'minimum_plan'),
            'valid_plan':('Is the proposed plan executable and successful?',valid,'exact'),
            'next_action':('Give the next action from the current state.',partial.expert_action(),'exact'),
            'preconditions':(f'Which conditions are required for {action_name}? Return sorted names.',sorted(preconditions[action_name]),'exact'),
            'effects':(f'Give the immediate specified state effects of a successful {action_name}.',effects[action_name],'exact'),
            'plan_cost':('What is the proposed plan action count?',len(proposed),'exact'),
            'goal_state':('After the proposed plan, is inserted and released true?',trial.success(),'exact'),
            'recovery_plan':(f'Return a complete insertion-and-release plan from this state. The initial part is {alignment}.',actions,'plan')}
        question,answer,kind=values[op];inputs={**demo['initial_observation'],'action_failures':'none'}
        if op in ('preconditions', 'effects'):
            inputs['queried_action'] = action_name
        if op in ['valid_plan','plan_cost','goal_state','repair_plan','remove_redundancy']:
            proposal=incomplete if op=='repair_plan' else [{'action':'inspect'},{'action':'inspect'}]+actions if op=='remove_redundancy' else proposed
            inputs={**inputs,'proposed_plan':proposal}
        if op=='next_action':inputs={**partial.observation(),'action_failures':'none'}
        spec={'question':question,'answer':answer,'scorer':kind,'inputs':inputs,'scene':nominal,'objective':'insert'}
        if kind == 'minimum_plan':
            spec['minimum_actions']=len(actions)
    else:
        scene['show_gravity']=nid=='N06';scene['show_bounds']=nid in ['N08','N12','N13']
        if nid == 'N12':
            scene['foreground_heading'] = scene['target_id']
        spec=geometry_task(scene,nid,op)
    return spec


# Generate scenarios, tasks, and optional observation images according to templates, combining public records with private scoring bases.
def make_item(template,seed,difficulty,group,media_directory=None, *, intervention=None):
    scene = create_scene(template, seed, difficulty, group)
    if intervention is not None:
        from capabilities.dataset_authoring.world_controls import intervene

        intervene(scene, intervention, template['primary_capabilities'][0])
    spec = build_task(scene, template)
    nid=template['primary_capabilities'][0];images=[]
    if media_directory is not None and template['input_mode'] in ['image','image_sequence']:
        media_directory=Path(media_directory);media_directory.mkdir(parents=True,exist_ok=True)
        frames,_=observed_scenes(scene,nid) if template['input_mode']=='image_sequence' else ([scene],None)
        for i,frame in enumerate(frames):
            path=media_directory/f'{i}.png'
            if intervention is not None and path.exists():
                raise ValueError('World interventions require a separate fresh rendering directory')
            if not path.exists():render(frame,path)
            images.append(str(path.resolve()))
    inputs=spec.get('inputs',{})
    if template['input_mode']=='image':inputs={'target_id':scene['target_id'],'reference_id':scene['reference_id'],
        'label_format':'number k in image means object_k','category':scene['category'],'grid_spacing':1,
        'heading_marker':'white line from center to black dot','coordinate_units':'grid units unless question asks pixels',
        'bounding_regions':'thin labeled rectangle outlines show complete object bounds' if scene.get('show_bounds') else 'infer the outer silhouette bounds from the image'}
    public={'template_id':template['id'],'capabilities':template['primary_capabilities'],'scene_group':group,
            'input_mode':template['input_mode'],'difficulty':difficulty,'condition':'natural',
            'question':spec['question']+' Return only the JSON answer.','inputs':inputs,'images':images,
            'interaction':template['input_mode']=='interactive'}
    authority={k:v for k,v in spec.items() if k not in ['question','inputs']}
    authority['scene']=spec.get('scene',scene);authority['provenance']='program_generated_world'
    if template['query'] in ['center_pixels','bbox_pixels']:authority['tolerance']=2
    if nid=='N07' and template['query'] in ['heading','clockwise_turn','counterclockwise_turn','relative_heading','rotate_to','face_reference']:authority['tolerance']=5
    if nid=='N06' and template['query'] in ['down_angle','camera_roll','gravity_rotation']:authority['tolerance']=3
    if nid=='N04' and template['query'] in ['rotation','heading']:authority['tolerance']=3
    if spec.get('path_rule'):authority['path_graph']=inputs.get('map',scene['graph'])
    return public,authority


def _world_number(group):
    return int(group.rsplit('/world_', 1)[1])


def _partition(group):
    index = _world_number(group) % 20
    return PARTITIONS[0 if index < 12 else 1 if index < 15 else 2 if index < 17 else 3]


def _world_splits(selected, seed, count, heldout, workspace):
    worlds = {(template['scene_family'], template['scene_profile'])
              for template in selected}
    explicit = {f'{family}/{profile}/world_{number:06d}'
                for family, profile in worlds if profile in heldout or f'{family}/{profile}' in heldout
                for number in range(seed, seed + count)}
    proposed = {f'{family}/{profile}/world_{number:06d}': _partition(f'{family}/{profile}/world_{number:06d}')
                for family, profile in worlds for number in range(seed, seed + count)}
    proposed.update(dict.fromkeys(explicit, 'sealed_test'))
    unverified = set()
    if workspace is not None:
        from storage.spatial_partition_history import reconcile_spatial_history

        history = reconcile_spatial_history(workspace, for_groups=proposed)
        unverified = set(history["unverified"])
        assigned = assign_partitions(workspace, {group: split for group, split in proposed.items()
                                                 if group not in unverified})
        groups = {group: ('sealed_test' if split == 'sealed' else split)
                  for group, split in assigned.items()}
        groups.update(dict.fromkeys(unverified))
        if unverified and not assigned:
            raise ValueError(f"Spatial partition history unavailable for {len(unverified)} requested source group(s)")
    elif explicit:
        raise ValueError('Explicit holdout requires the shared partition ledger')
    else:
        groups = proposed
    excluded = {group for group, split in groups.items()
                if split not in PARTITIONS or group in explicit and split != 'sealed_test'}
    return {group: groups[group] for group in groups.keys() - excluded}, explicit, excluded, unverified


GENERATOR_REVISION = 'world-v3'


def _item_identity(template, number, condition):
    return f"{template['id']}.{GENERATOR_REVISION}.{number}.{condition}"


def _gold_submission(gold):
    if gold['scorer'] == 'environment':
        return [step['action'] for step in gold['demonstration']['trajectory']]
    return json.dumps(gold['answer'], ensure_ascii=False)


# Produce spatial tasks and control conditions according to fixed scenario groups, ensuring same-source worlds remain in the same data partition.
def generate(args,directory,config=None):
    root=Path(directory)/'dataset'
    excluded_ids = args.get('exclude_template_ids') or ()
    selected=generation_profiles(capability=args.get('capability'), template_ids=args.get('template_ids'),
                                 exclude_template_ids=excluded_ids)
    if not selected:raise ValueError('No matching templates')
    profiles=sorted({t['scene_profile'] for t in profile_templates()})
    groups_per_profile=int(args.get('groups_per_profile',20));seed=int(args.get('seed',42000))
    if groups_per_profile < 1:
        raise ValueError('groups_per_profile must be positive')
    counts=Counter();failures=[];template_counts=Counter();answer_counts=defaultdict(Counter)
    heldout=set(args.get('heldout_profiles',[]));conditions=args.get('conditions',['natural'])
    if (not isinstance(conditions, (list, tuple)) or not conditions
            or any(condition not in CONDITIONS for condition in conditions)):
        raise ValueError('Provide a nonempty list of supported spatial observation conditions')
    conditions = list(dict.fromkeys(conditions))
    render_media=args.get('render',True)
    if not render_media and any(t['input_mode'] in ['image','image_sequence'] for t in selected):
        raise ValueError('Visual training items require rendered observations. Select structured tasks to generate without images.')
    access = current_access()
    workspace = access.root_path if access is not None else args.get('_workspace')
    groups, explicit, excluded_worlds, unverified_worlds = _world_splits(selected, seed, groups_per_profile, heldout, workspace)
    root.mkdir(parents=True)
    handles={}
    questions=[]
    with ExitStack() as outputs:
        for partition in PARTITIONS:
            folder=root/partition;folder.mkdir()
            handles[partition]=[outputs.enter_context((folder/name).open('w',encoding='utf8'))
                                for name in ['questions.jsonl','authority.jsonl','sft.jsonl']]
        for template in selected:
            family=template['scene_family'];profile=template['scene_profile']
            profile_index=profiles.index(profile)
            reference=contract_reference(template['id'])
            for number in range(seed,seed+groups_per_profile):
                group=f'{family}/{profile}/world_{number:06d}'
                if group not in groups:
                    continue
                partition=groups[group]
                row_seed=number+profile_index*10000;difficulty=1+(number-42000)%3
                media=root/partition/'media'/family/profile/f'{number:06d}'/template['primary_capabilities'][0]
                base,truth=make_item(template,row_seed,difficulty,group,media if render_media else None)
                base['images']=[Path(p).relative_to(root.resolve()).as_posix() for p in base['images']]
                matched = (template['primary_capabilities'][0], template['query']) in {
                    ('N15', 'future_point'), ('N24', 'insert'), ('N11', 'center'), ('N11', 'bbox'),
                    ('N11', 'correction'),
                } or template.get('evidence_variant') == 'local_visits'
                chosen_conditions=conditions if matched or args.get('all_controls') else ['natural']
                if partition == 'sealed_test':
                    chosen_conditions=[condition for condition in chosen_conditions if condition == 'natural']
                for condition in dict.fromkeys(chosen_conditions):
                    public,private=apply_condition(base,truth,condition)
                    item_id=_item_identity(template, number, condition)
                    public.update(id=item_id,partition=partition,holdout='structural_profile' if group in explicit else 'world',
                                  **reference)
                    private.update(id=item_id,template_id=template['id'],scene_group=group,**reference)
                    measured=score(private,_gold_submission(private),question=public)
                    if not measured['success']:
                        failures.append({'id':item_id,'reason':'answer_replay_failed', 'error':measured.get('error')})
                        continue
                    questions.append(public)
                    for index,row in enumerate([public,private]):handles[partition][index].write(json.dumps(row,ensure_ascii=False)+'\n')
                    common={k:public[k] for k in ['capabilities','template_id','scene_group','condition','difficulty','input_mode',
                                                 'contract_id','contract_version']}
                    if partition=='train':
                        if private['scorer']=='environment':
                            for step,row in enumerate(private['demonstration']['trajectory']):
                                observation=deepcopy(row['observation'])
                                if public.get('assistance'):observation['assistance']=public['assistance']
                                if public.get('assistance',{}).get('next_action_available'):observation['next_action']=row['action']
                                training={**common,'id':item_id+f'.step{step}',
                                    'messages':[{'role':'user','content':public['question']+'\n'+json.dumps(observation,ensure_ascii=False)},
                                                {'role':'assistant','content':json.dumps(row['action'],ensure_ascii=False)}], 'images':[]}
                                handles[partition][2].write(json.dumps(training,ensure_ascii=False)+'\n')
                        else:
                            training={**common,'id':item_id,'messages':[
                                {'role':'user','content':public['question']+'\n'+json.dumps(public['inputs'],ensure_ascii=False)},
                                {'role':'assistant','content':json.dumps(private['answer'],ensure_ascii=False)}], 'images':public['images']}
                            handles[partition][2].write(json.dumps(training,ensure_ascii=False)+'\n')
                    counts[partition]+=1;template_counts[template['id']]+=1
                    if condition=='natural':answer_counts[template['id']][json.dumps(private['answer'],sort_keys=True)]+=1
    bank=publish_bank(root, root, questions, layout='partitioned', replayed=True)
    report={'templates':len(selected),'excluded_template_ids':sorted(excluded_ids),'per_capability_templates':dict(Counter(t['primary_capabilities'][0] for t in selected)),
        'items':dict(counts),'scene_groups':len(groups),'group_partitions':groups,'template_counts':dict(template_counts),
        'failed_demonstrations':failures,'source':'program','generator_revision':GENERATOR_REVISION,
        'model_api_calls':0,'rendered':render_media,
        'conditions':conditions,'structural_heldout_profiles':sorted(heldout),
        'partition_ledger_version':2 if workspace is not None else None,
        'partition_schema':'benchforge.source-partitions/v2','excluded_source_groups':sorted(excluded_worlds),
        'unverified_history_source_groups':sorted(unverified_worlds),
        'split_semantics':'Persistent source-group membership. Sealed items use natural observations.',
        'quality':{'constant_answer_templates':[tid for tid,bins in answer_counts.items() if len(bins)==1 and sum(bins.values())>=5 and not bins.get('null') and not (tid.split('.')[1]=='cycle' and bins.most_common(1)[0][0]=='false')],
                   'answer_cardinality':{tid:len(bins) for tid,bins in answer_counts.items()},
                   'dominant_answer_templates':[{'template_id':tid,'answer':bins.most_common(1)[0][0],'fraction':bins.most_common(1)[0][1]/sum(bins.values())} for tid,bins in answer_counts.items() if sum(bins.values())>=5 and bins.most_common(1)[0][1]/sum(bins.values())>=.9],
                   'largest_answer_fraction':{tid:max(bins.values())/sum(bins.values()) for tid,bins in answer_counts.items()},
                   'failed_episodes_excluded':len(failures),'image_paths':'relative to dataset root'}}
    write_json(root/'manifest.json',report)
    return {'dataset':str(root),'manifest':str(root/'manifest.json'),'question_bank':str(bank),
            'templates':len(selected),'items':dict(counts),'failed_demonstrations':len(failures)}
