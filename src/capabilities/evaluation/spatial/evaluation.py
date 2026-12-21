"""Saved-answer evaluation and interactive policy replay with program GT."""
import json
from collections import Counter
from collections import defaultdict
from pathlib import Path
from capabilities.evaluation.spatial.scoring import score
from storage.json_io import write_json
from storage.artifacts import unique
from capabilities.dataset_authoring.spatial.environments import environment


# 从UTF-8 JSONL文件读取所有非空记录。
def read_rows(path):
    with Path(path).open(encoding='utf8') as handle:return [json.loads(line) for line in handle if line.strip()]


# 按固定数据分区评估静态答案或在交互环境执行动作序列，输出逐题及能力指标。
def evaluate(args,directory,config=None):
    dataset=Path(args['dataset']);partition=args.get('partition','curriculum_dev')
    questions=read_rows(dataset/partition/'questions.jsonl')
    question_ids=set(unique(questions))
    if not question_ids:
        raise ValueError('Cannot evaluate an empty spatial dataset')
    authority=unique(read_rows(dataset/partition/'authority.jsonl'))
    if set(authority)!=question_ids:
        raise ValueError('Spatial authority must have one record for every question ID')
    submitted=unique(read_rows(args['predictions']))
    unknown=set(submitted)-question_ids
    if unknown:
        raise ValueError(f'Unknown prediction IDs: {sorted(unknown)}')
    predictions={identity:row.get('prediction') for identity,row in submitted.items()}
    results=[]
    for q in questions:
        identity=str(q['id'])
        truth=authority[identity];answer=predictions.get(identity)
        if identity not in predictions:measured={'success':False,'score':0,'parse_ok':False,'error':'missing_prediction'}
        elif truth['scorer']=='environment':
            env=environment(truth['scene'],q['capabilities'][0],q['template_id'].split('.')[1])
            try:
                for action in answer:
                    response=env.step(action)
                    if response['done']:break
                measured={'success':env.success(),'score':float(env.success()),'parse_ok':True,'error':None if env.success() else 'environment_goal_incomplete','environment_steps':len(env.trace)}
            except (KeyError,ValueError,TypeError,StopIteration):measured={'success':False,'score':0,'parse_ok':False,'error':'invalid_action'}
        else:measured=score(truth,answer)
        results.append({**{k:q[k] for k in ['id','template_id','capabilities','scene_group','partition','input_mode','difficulty','condition']},**measured})
    by_cap=defaultdict(list)
    for row in results:
        for c in row['capabilities']:by_cap[c].append(row)
    summary={c:{'success_rate':sum(r['success'] for r in rows)/len(rows),'samples':len(rows),'scenes':len({r['scene_group'] for r in rows})} for c,rows in by_cap.items()}
    path=Path(directory)/'feedback.jsonl';path.write_text(''.join(json.dumps(row,ensure_ascii=False)+'\n' for row in results),encoding='utf8')
    write_json(Path(directory)/'report.json',{'partition':partition,'by_capability':summary,'macro_success':sum(v['success_rate'] for v in summary.values())/len(summary),'errors':dict(Counter(r['error'] for r in results if r['error']))})
    return {'feedback':str(path),'report':str(Path(directory)/'report.json'),'partition':partition,'by_capability':summary}
