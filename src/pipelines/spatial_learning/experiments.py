"""Run A/B/C from the same initial checkpoint, dataset, seed and update budget."""
import json
from pathlib import Path
from pipelines.spatial_learning.training import run
from storage.json_io import write_json
from capabilities.evaluation.spatial.evaluation import read_rows


# Run three curriculum experiments independently from the same initial checkpoint for each seed, then aggregate and compare results.
def experiment(args,directory,config=None):
    settings=json.loads(Path(args['config']).read_text(encoding='utf8'));root=Path(args.get('run',Path(directory)/'comparison'))
    seeds=args.get('seeds',[settings.get('seed',11)])
    if not isinstance(seeds,list) or any(type(seed) is not int or not -(2**63) <= seed < 2**64 for seed in seeds):
        raise ValueError('Experiment seeds must be a list of integers between -2**63 and 2**64 - 1')
    if len(set(seeds)) != len(seeds):
        raise ValueError('Experiment seeds must be unique')
    initial=settings.get('initial_checkpoint') or settings.get('model')
    if seeds and not initial:
        raise ValueError('A/B/C comparison requires initial_checkpoint or model')
    results=[];summary=root/'comparison.json'
    write_json(summary,{'runs':results,'budget':'same optimizer updates, batch size and pool; realized time/tokens reported separately','sealed_test_used':False})
    for seed in seeds:
        for arm in ['A','B','C']:
            # Reinitialization restores the same initial checkpoint and RNG.
            import torch
            torch.manual_seed(seed)
            arm_config={**settings,'seed':seed,'condition':arm};arm_config.pop('resume',None)
            # Each arm starts from the same caller-supplied initial checkpoint;
            # a run-local copy prevents one arm from mutating the next arm.
            arm_config['model']=initial
            directory=root/f'seed_{seed}'/arm
            result=run(arm_config,directory)
            events=read_rows(directory/'events.jsonl');updates=[e for e in events if e['event']=='update']
            results.append({'seed':seed,'condition':arm,'checkpoint':result['checkpoint'],
                'initial_selection':result['initial_selection'],'final_selection':result['final_selection'],
                'update_steps':len(updates),'update_seconds':sum(e['seconds'] for e in updates),
                'input_tokens':sum(e.get('input_tokens',0) for e in updates),
                'supervised_tokens':sum(e.get('supervised_tokens',0) for e in updates)})
            write_json(root/'comparison.json',{'runs':results,'budget':'same optimizer updates, batch size and pool; realized time/tokens reported separately','sealed_test_used':False})
    return {'comparison':str(root/'comparison.json'),'runs':results}
