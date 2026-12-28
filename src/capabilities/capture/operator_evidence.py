"""Bounded access to task evidence, including failed revisions, without authority GT."""
import json
from pathlib import Path
import re

PUBLIC_RELEASE_FILES = {'release/'+name for name in (
    'complete.json', 'collection_report.json', 'data_selection.json', 'item_reviews.json',
    'model_bundle.json', 'model_bundle.zip', 'scene_bundle.zip', 'interaction_bundle.zip')}


# Determine whether the requested file belongs to a collection evidence type that can be disclosed to the operator.
def _allowed(name):
    return (name in {'program.json','submitted_program.json','program_handoff.json','proposal.json','repair_seed.json','scene_review.json','progress.json','geometry_preview.json','repair_context.json','repair_changes.json','data_selection.json','generation_stage.json','layout_estimate.json','layout_estimate_overlay.png',
                     'scene_preflight.json','scene_admission.json','scene_acceptance.json','scene_brief.json','scene_brief_alignment.json',
                     'task_layout.json','task_layout_preview.png','task_layout_correspondence.json',
                     'layout_reference.png','layout_reference.json','reference_instances.json','scene_program_draft.json','scene_assembly.json','generation/reference.png','generation/input_mask.png','generation/asset_ref.json','generation/asset_request.json','capture/program.json','capture/report.json','capture/evidence.json','layout/reference.png','layout/receipt.json','layout/reference_layout/layers.json'}
            or bool(re.fullmatch(r'assembly_(?:[1-9]|[12][0-9]|3[01])_program\.json', name))
            or bool(re.fullmatch(r'layout/reference_layout/(?:layers/[1-5]/(?:[A-Za-z0-9_]+/)?(?:revealed|edit_mask)\.png|assets/[A-Za-z0-9_]+/crop/(?:object|mask)\.png)',name))
            or bool(re.fullmatch(r'layout/reference_layout/(?:layout_estimate\.json|layout_estimate_overlay\.png|depth_aligned\.npy|segmentation/mask_\d+\.png|depth/depth\.png|assets/[A-Za-z0-9_]+/(?:asset\.glb|asset\.json|mesh\.json|reference\.png|input_mask\.png))',name))
            or bool(re.fullmatch(r'capture/view_\d+(?:\.png|\.json|_(?:depth|semantic|instance|normal_world|range|valid)\.npy(?:\.zst)?)',name))
            or bool(re.fullmatch(r'isaac_sim/attempt_\d+/view_\d+-alignment\.png', name))
            or name in {'capture/scene.usda', 'capture/scene.usdc', 'capture/scene.usdz'}
            or bool(re.fullmatch(r'capture/interaction_\d+_(?:before\.png|after\.png|trajectory\.json)',name))
            or bool(re.fullmatch(r'capture/interaction_\d+(?:\.mp4|_recording\.json|_frames\.zip|_spatialtree\.json|_spatialtree\.zip)',name))
            or name in PUBLIC_RELEASE_FILES
            or bool(re.fullmatch(r'release/images/[^/]+\.png',name))
            or bool(re.fullmatch(r'model_calls/scene_plan_\d+/(?:validation_error|response|parse_error|geometry_preview)\.json',name))
            or bool(re.fullmatch(r'(?:generation|generation_stage)/[a-zA-Z0-9_./-]+\.(?:png|jpg|jpeg|json|npy|npz|glb|gltf|ply|obj)',name))
            or bool(re.fullmatch(r'generation/[a-zA-Z0-9_-]+/(?:reference\.png|input_mask\.png)',name)))


def registered_public_sensor_asset(store, task_id, revision, folder, name):
    """Resolve a published sensor file through its authorized native episode receipt."""
    if not isinstance(name, str):
        return False
    match = re.fullmatch(r'registered_trajectories/(trajectory-[0-9a-f]{32})/public-sensors/[A-Za-z0-9_.-]+', name)
    if not match:
        return False
    from capabilities.scene_library.acceptance import accepted_scene_source
    from capabilities.scene_library.registered_episode_receipts import registered_native_episodes
    from service_access.access_scope import current_access

    caller = current_access()
    if caller is None:
        raise PermissionError('Registered sensor evidence requires a verified conversation')
    scene, _, producer = accepted_scene_source(store, task_id, revision)
    if Path(scene['source_directory']) != folder:
        raise PermissionError('Registered sensor evidence must use the accepted scene revision')
    same_library = producer is None or (producer.scope.host_id, producer.scope.owner_id) == (
        caller.scope.host_id, caller.scope.owner_id)
    engine = getattr(getattr(store, 'repo', None), 'engine', None)
    episodes = registered_native_episodes(
        scene, [match.group(1)],
        handoff_engine=engine if same_library and not caller.scene_assignment else None)
    source = str(folder / name)
    if not any(source in sensor['assets'] for episode in episodes for sensor in episode.get('public_sensors', [])):
        raise PermissionError('Only the registered episode public sensor assets can be read')
    return True


# List or read collection evidence files within task, version, and workspace permission scopes.
def evidence(store,task_id,revision=None,file=None,workspace_id=None, *, approved_artifacts=None):
    if file == '':
        file = None
    if workspace_id == '':
        workspace_id = None
    if file == 'capture/scene_acceptance.json':
        file = 'scene_acceptance.json'
    snapshot=store.snapshot(task_id.split('.')[0])
    task=next((t for t in snapshot['tasks'] if t['id']==task_id),None)
    if task is None:raise ValueError('task not found in run')
    base=(store.root/task_id).resolve()
    if not base.is_relative_to(store.root.resolve()):raise ValueError('invalid task path')
    if revision is not None and (type(revision) is not int or revision<0):raise ValueError('revision must be a nonnegative integer')
    revision=task['unit']['revision'] if revision is None else revision
    folder=base/f'revision_{revision}'
    if not folder.is_dir():raise ValueError('revision evidence is unavailable')
    approved = None if approved_artifacts is None else {
        Path(path).relative_to(folder).as_posix() for path in approved_artifacts if Path(path).is_relative_to(folder)
    }
    if approved is not None and file is None:
        if workspace_id is not None:
            raise ValueError('workspace_id requires a file to copy')
        files = []
        for name in sorted(approved):
            source = folder / name
            if not _allowed(name) or not source.is_file() or source.resolve() != source:
                continue
            files.append({'file': name, 'bytes': source.stat().st_size})
        names = {row['file'] for row in files}
        views = sorted(int(match[1]) for name in names
                       if (match := re.fullmatch(r'capture/view_(0|[1-9][0-9]{0,3})[.]json', name))
                       and f'capture/view_{match[1]}.png' in names)
        result = {'task_id': task_id, 'state': 'SUCCEEDED', 'revision': revision,
                  'revisions': [{'revision': revision, 'files': files}], 'scope': 'accepted revision only'}
        if views:
            result['view_indices'] = views
            result['object_lookup'] = {'task_id': task_id, 'revision': revision,
                                       'file': f'capture/view_{views[0]}.json', 'json_pointer': '/objects'}
            result['next_action'] = ('Call benchforge_scene_evidence with object_lookup for the first view. '
                                     'For another view choose its listed JSON file. Use objects[].object_id '
                                     'with this task_id, revision and corresponding views for task-code project.')
        return result
    stage_path=folder/'generation_stage.json'
    stage=json.loads(stage_path.read_text()) if approved is None and stage_path.is_file() else {}
    stage_files={row['file'] for row in stage.get('files',[])}
    result={'task_id':task_id,'state':task['state'],'revision':revision,'latest_revision':task['unit']['revision'],
            'scope':'production evidence and public exports; export availability is separate from quality acceptance; authority answers are excluded'}
    if file is None:
        if workspace_id is not None:raise ValueError('workspace_id requires a file to copy')
        rows=[]
        for rev in sorted(base.glob('revision_*'),key=lambda p:int(p.name.split('_')[-1])):
            files=[]
            candidates=[*rev.glob('*.json'),*rev.glob('capture/*'),*(rev/'generation').rglob('*'),*(rev/'generation_stage').rglob('*'),*(rev/'release').rglob('*'),*rev.glob('model_calls/scene_plan_*/*.json')]
            candidates.extend(rev.glob('isaac_sim/attempt_*/view_*-alignment.png'))
            for path in candidates:
                name=path.relative_to(rev).as_posix()
                if _allowed(name) and path.is_file() and not path.is_symlink():files.append({'file':name,'bytes':path.stat().st_size})
            summary={'revision':int(rev.name.split('_')[-1]),'files':files,'captured_views':sum(bool(re.fullmatch(r'capture/view_\d+\.png',x['file'])) for x in files),
                     'released':(rev/'release/complete.json').is_file()}
            report=rev/'capture/report.json'
            if report.is_file():
                data=json.loads(report.read_text(encoding='utf8'));interaction=data.get('interaction',{})
                summary['interaction']={'validated':interaction.get('validated'),
                    'actions':[{k:a.get(k) for k in ('id','status','success','checks','translation_m','trajectory_file','before_image','after_image')} for a in interaction.get('action_results',[])]}
            rows.append(summary)
        result['revisions']=rows
        if stage:result['generation']=stage
        result['layout_files']=[{'file':'layout/'+p.name,'bytes':p.stat().st_size} for p in (base/'layout').glob('*') if _allowed('layout/'+p.name) and p.is_file()]
        return result
    if isinstance(file,str) and re.fullmatch(r'(?:capture|release|generation|generation_stage|layout)(?:/[a-zA-Z0-9_-]+)*',file):
        directory=(base/file if file=='layout' or file.startswith('layout/') else folder/file).resolve()
        if not directory.is_relative_to(base):raise ValueError('invalid evidence directory')
        result.update(directory=file,files=[{'file':file+'/'+p.relative_to(directory).as_posix(),'bytes':p.stat().st_size}
            for p in sorted(directory.rglob('*')) if p.is_file() and not p.is_symlink()
            and _allowed(file+'/'+p.relative_to(directory).as_posix())
            and (approved is None or file+'/'+p.relative_to(directory).as_posix() in approved)],
            copy_scope='directory listing only; request a listed file with workspace_id to copy it')
        return result
    if file == 'capture/native_geometry.usdc':
        raise ValueError('List file="capture" for the available scene.usda, scene.usdc or scene.usdz exports.')
    public_sensor = registered_public_sensor_asset(store, task_id, revision, folder, file)
    if not isinstance(file,str) or not (_allowed(file) or file in stage_files or public_sensor):raise ValueError('only listed evidence and public export files may be read; authority answers, training answers and code are excluded')
    if approved is not None and file not in approved and not public_sensor:
        views = sorted(int(match[1]) for name in approved
                       if (match := re.fullmatch(r'capture/view_([0-9]{1,4})[.]json', name))
                       and f'capture/view_{match[1]}.png' in approved)
        raise PermissionError('Only certified artifacts of the accepted scene revision can be read. '
                              f'Certified view indices for revision {revision}: {views[:64]}. '
                              'Omit file and workspace_id to list all approved files.')
    source=(base/file if file.startswith('layout/') else folder/file).resolve()
    if approved is not None and source != folder / file:
        raise PermissionError('Accepted scene artifact path changed')
    if not source.is_relative_to(base) or not source.is_file():
        unit = task['unit']
        if (file == 'scene_acceptance.json' and revision == unit['revision'] and unit.get('workflow') == 'scene'
                and task['state'] in {'PENDING', 'READY', 'RUNNING'} and source == folder / file and not source.exists()):
            return {**result, 'file': file, 'available': False, 'scene_acceptance': 'pending',
                    'phase': unit.get('phase'), 'next': 'The capture watcher will notify this session when review finishes.'}
        available=[int(p.name.split('_')[-1]) for p in base.glob('revision_*') if (p/file).is_file()]
        hint = ' Supply revision explicitly to read a listed result.' if available else ' Omit file to list available evidence.'
        raise ValueError(f'{file} is absent in revision {revision}; available_revisions={sorted(available)}.' + hint)
    result.update(file=file,bytes=source.stat().st_size,source_path=str(source))
    if re.fullmatch(r'capture/view_\d+\.png',file) and source.with_suffix('.json').is_file():
        frame=json.loads(source.with_suffix('.json').read_text(encoding='utf8'))
        result['image_context']={
            'metadata_file':str(Path(file).with_suffix('.json').as_posix()),
            'image_size':frame['image_size'],'camera':frame['camera'],
            'visible_object_columns':['object_id','label','bbox_xyxy','visible_pixels'],
            'visible_objects':[[obj['object_id'],obj['label'],obj['bbox_2d']['xyxy'],obj['mask']['area_px']]
                               for obj in frame['objects']]}
    if workspace_id is not None:
        if not isinstance(workspace_id,str) or not re.fullmatch('[a-z][a-z0-9_-]{0,63}',workspace_id):raise ValueError('invalid workspace_id')
        from service_access.task_paths import task_directory
        workspace = task_directory(workspace_id)
        # Unique copy names keep earlier evidence snapshots and generated task files intact.
        import uuid
        target=workspace/('evidence_'+uuid.uuid4().hex[:8]+'_'+source.name)
        from storage.confined_files import copy_output
        from service_access.access_scope import current_access
        with source.open('rb') as stream:
            copy_output(current_access().root_path, stream, target)
        result.update(workspace_file=str(target),source_path=str(target),original_source_path=str(source),
                      copy_scope='task copy; original_source_path identifies the service evidence')
    elif source.suffix=='.json':
        if source.stat().st_size>512*1024:raise ValueError('large JSON: provide workspace_id and inspect the task copy')
        result['data']=json.loads(source.read_text(encoding='utf8'))
    elif source.suffix.lower() in {'.png','.jpg','.jpeg'}:
        result['image_path']=str(source)
    else:
        result.update(source_path=str(source),format=source.suffix.lstrip('.'))
    return result
