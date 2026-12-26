"""Windowed local-model SFT with real development feedback and resumable state.

No provider endpoint is used: inference and parameter updates use the selected
checkpoint. Optional backend imports are deferred until training starts.
"""
import json
import os
import random
import time
import sys
import subprocess
import uuid
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
from pipelines.spatial_learning.curriculum import allocate, curriculum_settings, validate_allocation
from pipelines.spatial_learning.curriculum import update_state
from capabilities.dataset_authoring.dataset_bank import select_items, validate_spatial_partition
from capabilities.evaluation.spatial.evaluation import (
    grade_saved_answer, open_source, read_rows, synthetic_selection,
)
from service_access.access_scope import current_access, workspace_path
from storage.artifacts import unique
from storage.files import safe_path
from storage.json_io import write_json
from storage.dataset_partitions import canonical_partition
from capabilities.dataset_authoring.spatial.conditions import CONDITIONS
from capabilities.training.solver import TransformersSolver
from capabilities.dataset_authoring.spatial.answer_scoring import environment_outcome, open_environment
from storage.training_runs import emit
from storage.training_runs import read_guidance


# Run the solver on development problems or interactive environments, recording success, parsing, and latency metrics.
def development(solver,questions,truths,limit=None):
    rows=[]
    for question in questions[:limit] if limit else questions:
        start=time.monotonic();truth=truths[question['id']]
        if truth.get('scorer') == 'environment':
            env = open_environment(truth, question)
            parse_ok = True
            for _ in range(40):
                observation=env.observation()
                if question.get('assistance'):observation['assistance']=question['assistance']
                if question.get('assistance',{}).get('next_action_available'):observation['next_action']=env.expert_action()
                prompt={**question,'inputs':observation,'images':[]}
                try:
                    prediction=json.loads(solver.predict(prompt));response=env.step(prediction)
                except (ValueError,TypeError,KeyError,StopIteration):parse_ok=False;break
                if response['done']:break
            measured = environment_outcome(env, parse_ok=parse_ok)
        else:
            measured = grade_saved_answer(question, truth, solver.predict(question))
        rows.append({**{k:question[k] for k in ['id','template_id','capabilities','scene_group','partition','input_mode','difficulty','condition']},
                     **measured,'cost':time.monotonic()-start})
    return rows


# Resolve relative image references within the dataset to absolute paths required for training reads.
def resolve_media(rows,dataset):
    return [{**row,'images':[str((dataset/p).resolve()) for p in row.get('images',[])]} for row in rows]


def _formal_observations(question, root):
    from capabilities.dataset_authoring.observation_inputs import image_type, references
    from capabilities.dataset_authoring.production import observation_bundles

    def read_bytes(path, *, limit):
        with path.open('rb') as handle:
            raw = handle.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('Public learning observation exceeds its declared byte limit')
        return raw

    if any(ref['representation'] not in ('image', 'public_json') for ref in references(question)):
        return None
    observations, images = [], []
    for ref, path, contents, linked in observation_bundles(
        question, lambda name: safe_path(root, name, must_exist=True), read_bytes,
    ):
        parts = {'label': ref['label']}
        if 'timestamp_s' in ref:
            parts['timestamp_s'] = ref['timestamp_s']
        if ref['representation'] == 'image':
            linked = [path]
        else:
            parts['data'] = contents
        attachments = []
        for file in linked:
            if image_type(file.name):
                images.append(str(file))
                attachments.append({'image': len(images), 'file': file.name})
            elif file.suffix.lower() == '.json' and ref['representation'] == 'public_json':
                attachments.append({'file': file.name, 'data': json.loads(read_bytes(file, limit=2 * 1024 * 1024))})
            else:
                return None
        observations.append({**parts, 'attachments': attachments})
    return {'observations': observations} if observations else {}, images


def _formal_examples(bank, root, partition, template_ids):
    """Adapt accepted formal static questions to the local text/image solver."""
    from capabilities.evaluation.benchmark.protocol_scores import evaluation_templates

    training = partition == 'train'
    selected = {row['id']: row for row in select_items(
        bank, purpose='training' if training else 'evaluation', template_ids=template_ids,
    ) if row['partition'] == ('train' if training else 'dev')}
    questions = read_rows(root / 'questions.jsonl')
    truth = {row['item_id']: row for row in read_rows(root / 'authority.jsonl')}
    source_templates = evaluation_templates(root, {row['template_id'] for row in selected.values()}, frozen=True)
    supervised = ({row['item_id']: row for row in read_rows(root / 'sft.jsonl')} if training else {})
    output, authorities = [], {}
    for question in questions:
        item_id = question['item_id']
        if item_id not in selected:
            continue
        contract = selected[item_id]
        template = source_templates[contract['template_id']]
        if question.get('interaction') or template['protocol']['interaction_required']:
            continue
        observations = _formal_observations(question, root)
        if observations is None:
            continue
        inputs, images = observations
        binding = {name: contract[name] for name in ('template_id', 'contract_id', 'contract_version')}
        gold = {**truth[item_id], **binding, 'scoring_template': template}
        from capabilities.task_catalog.measurement_claims import claim_evidence

        claim = claim_evidence(template, verified=bank.get('acceptance') == 'formal_s5')
        difficulty = gold.get('difficulty') or {}
        from capabilities.task_catalog.composed_templates import normalize_band
        level = {'Basic': 1, 'Intermediate': 2, 'Advanced': 3, 'Challenge': 3}.get(normalize_band(difficulty.get('structural_band')), 1)
        prompt = question['question']
        row = {**binding, 'id': item_id, 'partition': partition, 'condition': contract['condition'],
               # An item with multiple targets measures their joint task. Catalog
               # associations alone do not give separate estimates for each skill.
               'capabilities': [claim['score_key']], 'claim_evidence': claim,
               'scene_group': contract['scene_group'],
               'input_mode': 'image' if images else 'structured', 'difficulty': level,
               'question': prompt, 'inputs': inputs, 'images': images}
        if training:
            messages = supervised[item_id]['messages']
            if inputs:
                messages = [{**messages[0], 'content': messages[0]['content'] + '\n' +
                             json.dumps(inputs, ensure_ascii=False)}, *messages[1:]]
            row['messages'] = messages
        output.append(row)
        authorities[item_id] = gold
    return output, authorities, _lineages(bank, ('train' if training else 'dev'))


def _lineages(bank, partition):
    return {identity for row in bank['items'] if row['partition'] == canonical_partition(partition)
            for name in ('scene_group', 'layout_id') if (identity := row.get(name))}


def _training_question_id(row):
    item, marker, step = row['id'].rpartition('.step')
    return item if marker and step.isascii() and step.isdigit() else row['id']


def _check_training_sources(rows, questions):
    by_id = unique(questions)
    inherited = ('scene_group', 'template_id', 'condition', 'input_mode', 'capabilities')
    for row in rows:
        item = by_id.get(_training_question_id(row))
        if (item is None or item.get('partition') != 'train'
                or any(row.get(field) != item.get(field) for field in inherited)):
            raise ValueError('SFT record has no matching training question with the same source group')


def _learning_source(bank, dataset, partition, template_ids):
    if bank is None and partition == 'train' and current_access() is not None:
        raise ValueError('Managed training requires an accepted question bank')
    if bank is not None and bank['source'] == 'formal':
        return _formal_examples(bank, dataset, partition, template_ids)
    purpose = 'training' if partition == 'train' else 'synthetic_evaluation'
    validate_spatial_partition(dataset, partition)
    folder = dataset / partition
    selected = synthetic_selection(bank, partition, purpose, template_ids)
    rows = read_rows(folder / ('sft.jsonl' if partition == 'train' else 'questions.jsonl'))
    if partition == 'train' and (bank is not None or current_access() is not None):
        _check_training_sources(rows, read_rows(folder / 'questions.jsonl'))
    if any(row.get('condition', 'natural') not in CONDITIONS for row in rows):
        raise ValueError('Spatial learning source contains an unknown observation condition')
    if selected is not None:
        rows = [row for row in rows if (
            _training_question_id(row) if partition == 'train' else row['id']) in selected]
    elif template_ids:
        rows = [row for row in rows if row['template_id'] in template_ids]
    authority = ({} if partition == 'train' else
                 {row['id']: row for row in read_rows(folder / 'authority.jsonl')})
    return resolve_media(rows, dataset), authority, (
        _lineages(bank, partition) if bank is not None else {row['scene_group'] for row in rows})


# Aggregate only successful records under natural conditions, calculating the average score for each capability.
def capability_scores(rows):
    bins=defaultdict(list)
    for row in rows:
        if row.get('condition','natural')=='natural':
            for cap in row['capabilities']:bins[cap].append(float(row['success']))
    return {cap:sum(v)/len(v) for cap,v in bins.items()}


# Select training samples based on prompt ratio and suggested difficulty, falling back to candidates with matching conditions if no difficulty match is found.
def select_record(rows,recommendation,rng):
    assisted=rng.random()<recommendation['hint_fraction']
    condition='supplied_intermediate' if assisted else 'natural'
    eligible=[r for r in rows if r.get('condition','natural')==condition and r.get('difficulty',1)==recommendation['difficulty']]
    if not eligible:eligible=[r for r in rows if r.get('condition','natural')==condition]
    if not eligible:
        eligible = [r for r in rows if r.get('condition', 'natural') in CONDITIONS]
    return rng.choice(eligible)


def _resume_contract(config, sources):
    from capabilities.dataset_authoring.dataset_bank import _file_stamp

    ignored = {'resume', 'windows'}
    settings = {key: value for key, value in config.items() if key not in ignored}
    evidence = []
    scanned = {}
    for bank, root in sources:
        if bank is not None:
            evidence.append({'dataset': str(root.resolve()), 'files': bank['files'],
                             'evidence_files': bank.get('evidence_files', {})})
            continue
        if root in scanned:
            evidence.append(scanned[root])
            continue
        paths = {path for name in ('train', 'curriculum_dev', 'selection_dev')
                 for path in (root / name).glob('*.jsonl')}
        for path in tuple(paths):
            if path.name in ('questions.jsonl', 'sft.jsonl'):
                paths.update(safe_path(root, image, must_exist=True) for row in read_rows(path)
                             for image in row.get('images', ()))
        scanned[root] = {'dataset': str(root.resolve()),
                         'files': {str(path.relative_to(root.resolve())): _file_stamp(path)
                                   for path in sorted(p.resolve() for p in paths)}}
        evidence.append(scanned[root])
    return {'settings': settings, 'sources': evidence}


# Load training and dev splits; execute curriculum windows, checkpoint selection, and recoverable training state saving.
def run(config,run_directory,solver=None):
    if current_access() is not None:
        config = _bind_learning_paths(config)
    windows=config.get('windows',3)
    steps_per_window=config.get('steps_per_window',20)
    batch_size=config.get('batch_size',1)
    if type(windows) is not int or windows < 0:
        raise ValueError('Training windows must be a nonnegative integer')
    for name,value in (('steps_per_window',steps_per_window),('batch_size',batch_size)):
        if type(value) is not int or value < 1:
            raise ValueError(f'Training {name} must be a positive integer')
    condition=config.get('condition','C')
    validate_allocation(steps_per_window*batch_size, condition)
    stages=config.get('stages',[])
    if not isinstance(stages,list):
        raise ValueError('Training stages must be a list of curriculum stage names')
    for stage in stages:
        validate_allocation(steps_per_window*batch_size, condition, stage)
    curriculum_settings(config.get('curriculum',{}))
    source = open_source(config['dataset'])
    sources = {config['dataset']: source}
    for name in ('curriculum_dataset', 'selection_dataset'):
        if config.get(name) and config[name] not in sources:
            sources[config[name]] = open_source(config[name])
    curriculum_source = sources[config.get('curriculum_dataset') or config['dataset']]
    selection_source = sources[config.get('selection_dataset') or config['dataset']]
    wanted = config.get('template_ids', ())
    training, _, train_groups = _learning_source(*source, 'train', wanted)
    by_template = defaultdict(list)
    for row in training:
        by_template[row['template_id']].append(row)
    dev, dev_truth, dev_groups = _learning_source(*curriculum_source, 'curriculum_dev', wanted)
    selection, selection_truth, selection_groups = _learning_source(*selection_source, 'selection_dev', wanted)
    if not wanted:
        dev = [row for row in dev if row['template_id'] in by_template]
        selection = [row for row in selection if row['template_id'] in by_template]
    if not by_template or not dev or not selection:
        raise ValueError('Training needs nonempty train, curriculum_dev and selection_dev in the selected task pool')
    if (any(bank is not None for bank, _ in (source, curriculum_source, selection_source))
            and (train_groups & (dev_groups | selection_groups) or dev_groups & selection_groups)):
        raise ValueError('Training and development bank sources must have disjoint scene and layout groups')
    root = Path(run_directory).resolve()
    frozen_resume = _resume_contract(config, (source, curriculum_source, selection_source))
    saved = None
    if config.get('resume'):
        resume = Path(config['resume']).resolve()
        saved = json.loads((resume / 'run-state.json').read_text(encoding='utf8'))
        previous = saved.get('resume_contract')
        if previous is None:
            # Old runs recorded effective settings in their run directory.
            prior = next((parent / 'config.json' for parent in resume.parents
                          if (parent / 'config.json').is_file()), None)
            if prior is None:
                raise ValueError('Legacy checkpoint has no original run configuration')
            settings = json.loads(prior.read_text(encoding='utf8'))
            previous = {'settings': {key: value for key, value in settings.items()
                                     if key not in {'resume', 'windows'}}}
        if (previous['settings'] != frozen_resume['settings']
                or previous.get('sources', frozen_resume['sources']) != frozen_resume['sources']):
            raise ValueError('Training resume requires the original configuration and dataset versions')
        if windows < saved['next_window']:
            raise ValueError('Training resume cannot roll back completed windows')
    root.mkdir(parents=True, exist_ok=True)
    rng = random.Random(config.get('seed', 11))
    capability_pool = {identity: rows[0]['capabilities'] for identity, rows in by_template.items()}
    # A fixed, stratified development sample is reused across windows and arms.
    # Rotate through development samples based on capability and condition, maintaining group coverage with a fixed random state.
    def sample_dev(rows,limit):
        buckets=defaultdict(list)
        for row in rows:buckets[(row['capabilities'][0],row['condition'])].append(row)
        for values in buckets.values():rng.shuffle(values)
        ordered=[]
        while any(buckets.values()):
            for values in buckets.values():
                if values:ordered.append(values.pop())
        return ordered[:limit] if limit else ordered
    dev=sample_dev(dev,config.get('dev_limit'));selection=sample_dev(selection,config.get('selection_limit'))
    solver=solver or TransformersSolver(config);state={'config':config.get('curriculum',{})};step=0;start_window=0
    if saved is not None:
        state=saved['curriculum'];step=saved['step'];start_window=saved['next_window']
        # Recursively convert JSON-restored lists to tuples for random sampler state restoration.
        def tuple_tree(value):return tuple(tuple_tree(v) for v in value) if isinstance(value,list) else value
        rng.setstate(tuple_tree(saved['sampler_state']))
        if saved['accepted_checkpoint'] != str(resume):
            accepted_path = saved['accepted_checkpoint']
            if current_access() is not None:
                accepted_path = workspace_path(accepted_path)
            solver.restore(accepted_path)
        else:
            solver.restore(resume)
    else:
        emit(root,'baseline_started',condition=condition,model=config.get('model'),backend=config.get('backend','transformers'))
        baseline=development(solver,dev,dev_truth)
        state=update_state(state,baseline,'base','baseline')
    reference=saved['reference_selection'] if config.get('resume') else development(solver,selection,selection_truth)
    reference_caps=capability_scores(reference);reference_score=sum(reference_caps.values())/len(reference_caps)
    accepted=Path(saved['accepted_checkpoint']) if config.get('resume') else root/'base'
    accepted_selection_score = reference_score
    if saved is not None:
        accepted_selection_score = saved.get('accepted_selection_score')
        if accepted_selection_score is None:
            accepted_scores = capability_scores(development(solver, selection, selection_truth))
            accepted_selection_score = sum(accepted_scores.values()) / len(accepted_scores)
    if not config.get('resume'):solver.save(accepted)
    write_json(root/'config.json',config)
    # Save course, step count, random state, and accepted checkpoints to support continuation from the next window.
    def save_state(path,next_window):
        write_json(path/'run-state.json',{'curriculum':state,'step':step,'next_window':next_window,'sampler_state':rng.getstate(),
            'resume_contract': frozen_resume, 'accepted_checkpoint':str(accepted.resolve()),
            'accepted_selection_score': accepted_selection_score,
            'reference_selection':reference,'reference_selection_score':reference_score})
    save_state(accepted,start_window)
    write_json(root/'state.json',state)
    emit(root,'development',window='baseline',mastery=state['mastery'],selection_score=accepted_selection_score,
         checkpoint=str(accepted), accepted=True)
    for window in range(start_window,windows):
        batches=steps_per_window
        categories={tid:'interactive' if rows[0].get('input_mode')=='interactive' else 'joint' if any(len(r['capabilities'])>1 for r in rows) else 'single' for tid,rows in by_template.items()}
        stages=config.get('stages',[]);stage=stages[min(window,len(stages)-1)] if stages else None
        allocation=allocate(state,batches*batch_size,condition,list(by_template),seed=config.get('seed',11)+window,categories=categories,stage=stage,capability_pool=capability_pool)
        recommendations={r['template_id']:r for r in allocation['allocation']}
        if condition=='A':
            for row in recommendations.values():row.update(hint_fraction=config.get('fixed_hint_fraction',.5),difficulty=1+window%3)
        plan=[row['template_id'] for row in allocation['allocation'] for _ in range(row['count'])];rng.shuffle(plan)
        applied_guidance=None
        write_json(root/f'window_{window}/allocation.json',allocation)
        emit(root,'allocation',window=window,condition=condition,counts={r['template_id']:r['count'] for r in allocation['allocation'] if r['count']})
        for offset in range(0,len(plan),batch_size):
            guidance=read_guidance(root)
            if guidance.get('pause'):emit(root,'paused',step=step)
            while guidance.get('pause'):
                time.sleep(.5);guidance=read_guidance(root)
            if guidance!=applied_guidance and guidance:
                emit(root,'guidance_applied',step=step,settings=guidance);applied_guidance=guidance
            if 'learning_rate' in guidance:
                for group in solver.optimizer.param_groups:group['lr']=guidance['learning_rate']
            for recommendation in recommendations.values():
                for key in ['hint_fraction','difficulty']:
                    if key in guidance:recommendation[key]=guidance[key]
            batch=[select_record(by_template[t],recommendations[t],rng) for t in plan[offset:offset+batch_size]];started=time.monotonic();metrics=solver.update(batch);step+=1
            elapsed=time.monotonic()-started
            for row in batch:state.setdefault('training_cost',{})[row['template_id']]=elapsed/len(batch)
            emit(root,'update',window=window,step=step,seconds=elapsed,conditions=[r.get('condition','natural') for r in batch],difficulty=[r.get('difficulty',1) for r in batch],categories=[categories[r['template_id']] for r in batch],**metrics)
        checkpoint=root/f'window_{window}/checkpoint';solver.save(checkpoint)
        feedback=development(solver,dev,dev_truth)
        candidate=update_state(state,feedback,str(checkpoint),f'window_{window}')
        selected=development(solver,selection,selection_truth);candidate_caps=capability_scores(selected);selected_score=sum(candidate_caps.values())/len(candidate_caps)
        missing_caps = sorted(reference_caps.keys() - candidate_caps.keys())
        retention = {cap: candidate_caps[cap] - value for cap, value in reference_caps.items()
                     if cap in candidate_caps}
        rollback = bool(missing_caps) or any(drop < -state['config']['retention_drop'] for drop in retention.values())
        if rollback:
            solver.restore(accepted);emit(root,'rollback',window=window,reference_score=reference_score,candidate_score=selected_score)
        else:
            state=candidate;accepted=checkpoint
            accepted_selection_score = selected_score
            # Retention uses the initial reference, not an ever-lowering moving reference.
            emit(root,'checkpoint_accepted',window=window,checkpoint=str(checkpoint),selection_score=selected_score)
        emit(root,'retention',window=window,by_capability=retention,missing_capabilities=missing_caps)
        save_state(checkpoint,window+1)
        save_state(accepted,window+1)
        write_json(root/'state.json',state)
        (root/f'window_{window}/feedback.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in feedback),encoding='utf8')
        emit(root,'development',window=window,mastery=candidate['mastery'],selection_score=selected_score,
             accepted=not rollback, checkpoint=str(checkpoint), accepted_checkpoint=str(accepted),
             accepted_selection_score=accepted_selection_score)
        if guidance.get('stop_after_window'):
            emit(root,'stopped_after_window',window=window,checkpoint=str(accepted));break
    emit(root,'completed',step=step,checkpoint=str(accepted),selection_score=accepted_selection_score,
         sealed_test_used=False)
    return {'run':str(root),'checkpoint':str(accepted),'steps':step,'state':str(root/'state.json'),
            'events':str(root/'events.jsonl'),'sealed_test_used':False,
            'initial_selection':reference_score, 'final_selection':accepted_selection_score}


# In managed environments, hand off training to an independent user service; standard command lines retain background process behavior.
def _start_training_process(command, *, cwd, log, env=None):
    """Keep background jobs outside a managed tool's cancellation scope.

    Ordinary CLI use keeps the existing detached-process behavior. Inside DSH,
    a user service owns the new job before the short-lived CLI returns.
    """
    cwd = str(Path(cwd).resolve())
    log = Path(log).resolve()
    environment = {**os.environ, **(env or {})}
    managed = environment.pop('BENCHFORGE_MANAGED_SUBPROCESS', None) == '1'
    if managed and os.name != 'nt':
        service = 'benchforge-job-' + uuid.uuid4().hex[:12] + '.service'
        request = ['systemd-run', '--user', '--collect', '--quiet', '--unit=' + service,
                   '--property=Type=exec', '--working-directory=' + cwd,
                   '--property=StandardInput=null', '--property=StandardOutput=append:' + str(log),
                   '--property=StandardError=append:' + str(log)]
        with TemporaryDirectory(prefix='benchforge-training-env-') as private:
            env_path = Path(private) / 'environment'
            with env_path.open('x', encoding='utf8') as handle:
                env_path.chmod(0o600)
                for key, value in environment.items():
                    value = ''.join(('\\' if ch in '\\"$`' else '') + ch for ch in value)
                    handle.write(f'{key}="{value}"\n')
            launch = subprocess.run([*request, '--property=EnvironmentFile=' + str(env_path), '--', *command],
                                    capture_output=True, text=True)
        if launch.returncode:
            raise RuntimeError('Background service could not start: ' + launch.stderr.strip())
        pid = int(subprocess.check_output(['systemctl', '--user', 'show', service,
                                          '--property=MainPID', '--value'], text=True).strip())
        return {'pid': pid, 'service': service, 'owner': 'systemd-user'}
    kwargs = {'start_new_session': True} if os.name != 'nt' else {
        'creationflags': subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
    with log.open('ab') as output:
        process = subprocess.Popen(command, cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
                                   stdout=output, stderr=subprocess.STDOUT, **kwargs)
    return {'pid': process.pid, 'owner': 'detached-process'}


def _bind_learning_paths(settings):
    return {**settings, **{name: str(workspace_path(settings[name]))
                            for name in ('dataset', 'curriculum_dataset', 'selection_dataset', 'resume')
                            if settings.get(name)}}


def _settings(path):
    if current_access() is None:
        return json.loads(Path(path).read_text(encoding='utf8'))
    from storage.confined_files import read_bytes

    path = workspace_path(path)
    value = json.loads(read_bytes(current_access().root_path, path, limit=1024 * 1024))
    return _bind_learning_paths(value)


# Handle training startup or state operations, creating background jobs and saving recoverable process receipts.
def train(args, directory, config=None):
    config_path = args.get('training_config_path', args.get('config'))
    if not config_path:
        raise ValueError('Provide a training configuration file')
    access = current_access()
    settings = _settings(config_path)
    if args.get('action') == 'start':
        run_dir = Path(args.get('run', Path(directory) / 'training'))
        command = [sys.executable, '-m', 'pipelines.spatial_learning.training']
        env = None
        if access is not None:
            from database.config import resolve_workspace_url
            from service_access.access_scope import sign_ticket
            from storage.operation_outputs import logical_path

            if not access.template_key or not os.environ.get('BENCHFORGE_SERVICE_CONFIG'):
                raise PermissionError('Managed training needs the configured BenchForge service authority')
            run_dir = workspace_path(logical_path(run_dir), must_exist=False)
            config_path = workspace_path(config_path)
            env = {'BENCHFORGE_TRAINING_ACCESS_TICKET': sign_ticket(access, access.template_key),
                   'BENCHFORGE_DATABASE_URL': resolve_workspace_url(access.root_path)}
            command.extend(('--managed-workspace', access.root_path))
        run_dir = run_dir.resolve()
        run_dir.mkdir(parents=True, exist_ok=True)
        command.extend(('--config', str(Path(config_path).resolve()), '--run', str(run_dir)))
        process = _start_training_process(command, cwd=Path.cwd(), log=run_dir / 'process.log', env=env)
        result = {**process, 'run': str(run_dir), 'log': str(run_dir / 'process.log')}
        write_json(run_dir / 'job.json', result)
        return result
    run_directory = args.get('run', Path(directory) / 'training')
    if access is not None and 'run' in args:
        run_directory = workspace_path(run_directory, must_exist=False)
    return run(settings, run_directory)


def _worker(args):
    if args.managed_workspace is None:
        return train(vars(args), Path(args.run))

    from database.config import database_context, resolve_workspace_url
    from database.engine import engine_for
    from service_access.access_scope import access_context, resolve_ticket
    from service_access.scene_service import load_service_client_config

    ticket = os.environ.pop('BENCHFORGE_TRAINING_ACCESS_TICKET', None)
    workspace = Path(args.managed_workspace).resolve(strict=True)
    service = load_service_client_config(os.environ['BENCHFORGE_SERVICE_CONFIG'], require_scene_policy=False)
    url = resolve_workspace_url(workspace)
    access = resolve_ticket(engine_for(url), ticket, service['operator_token'])
    if workspace != Path(access.root_path).resolve(strict=True):
        raise PermissionError('Detached training workspace does not match its Host identity')
    with access_context(access), database_context(url):
        return train(vars(args), Path(args.run))


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('--run', required=True)
    parser.add_argument('--managed-workspace', default=None, help=argparse.SUPPRESS)
    print(json.dumps(_worker(parser.parse_args())))
