"""Saved-answer evaluation and interactive policy replay with program GT."""
import json
from collections import Counter
from collections import defaultdict
from pathlib import Path
from service_access.access_scope import current_access
from capabilities.dataset_authoring.answer_contracts import AnswerContractError
from capabilities.dataset_authoring.answer_scoring import score
from storage.json_io import write_json
from capabilities.dataset_authoring.dataset_bank import (
    resolve_bank, select_items, validate_spatial_partition,
)
from storage.artifacts import unique
from storage.dataset_partitions import canonical_partition


# Read all non-empty records from a UTF-8 JSONL file.
def read_rows(path):
    with Path(path).open(encoding='utf8') as handle:return [json.loads(line) for line in handle if line.strip()]


def grade_saved_answer(question, authority, prediction, *, config=None):
    """Grade a bank item against its private frozen contract."""
    template = authority.get('scoring_template')
    if template is None:
        return score(authority, prediction, protocol='spatial', question=question)
    if template['id'] != question['template_id'] or authority.get('template_id') != template['id']:
        raise ValueError('Benchmark score requires a matching private frozen template')
    for field in ('contract_id', 'contract_version'):
        if field in question and question[field] != authority.get(field):
            raise ValueError('Public and private score contract references differ')
    try:
        parsed = json.loads(prediction) if isinstance(prediction, str) else prediction
        result = score(authority, parsed, template, config=config)
    except json.JSONDecodeError:
        return {'success': False, 'score': 0., 'parse_ok': False, 'error': 'invalid_json'}
    except AnswerContractError:
        return {'success': False, 'score': 0., 'parse_ok': False, 'error': 'invalid_answer'}
    success = result['success']
    return {**result, 'score': float(success), 'parse_ok': not result.get('format_error'),
            'error': None if success else 'invalid_answer' if result.get('format_error') else 'task_mismatch'}


def open_source(path):
    """Resolve a source dataset or its accepted bank receipt."""
    return resolve_bank(path)

def partition_selection(bank, partition, template_ids=()):
    """Read item grants separately from the partitioned files that hold them."""
    if bank is None:
        return None
    if bank['layout'] != 'partitioned':
        raise ValueError('Spatial replay requires partition folders and saved answer programs')
    group = canonical_partition(partition)
    if group == 'train':
        purpose = 'training'
    else:
        purpose = 'evaluation' if bank['acceptance'] == 's5_audited' else 'replay_evaluation'
    return {row['id'] for row in select_items(bank, purpose=purpose, template_ids=template_ids)
            if row['partition'] == group}


# Evaluate static answers or execute action sequences in interactive environments according to fixed data partitions, outputting per-question and capability metrics.
def evaluate(args,directory,config=None):
    bank, dataset = open_source(args['dataset'])
    partition = args.get('partition', 'curriculum_dev')
    if partition == 'train':
        raise ValueError('Spatial evaluation requires an evaluation partition')
    selected = partition_selection(bank, partition, args.get('template_ids', ()))
    validate_spatial_partition(dataset, partition)
    questions = read_rows(dataset / partition / 'questions.jsonl')
    question_ids = set(unique(questions))
    authority = unique(read_rows(dataset / partition / 'authority.jsonl'))
    if set(authority) != question_ids:
        raise ValueError('Spatial authority must have one record for every question ID')
    if selected is not None:
        if selected - question_ids:
            raise ValueError('Question bank selection points to missing items')
        question_ids = selected
        questions = [row for row in questions if str(row['id']) in selected]
    if not question_ids:
        raise ValueError('Cannot evaluate an empty spatial dataset')
    submitted = unique(read_rows(args['predictions']))
    unknown=set(submitted)-question_ids
    if unknown:
        raise ValueError(f'Unknown prediction IDs: {sorted(unknown)}')
    predictions={identity:row['prediction'] for identity,row in submitted.items() if 'prediction' in row}
    results=[]
    for q in questions:
        identity=str(q['id'])
        truth=authority[identity];answer=predictions.get(identity)
        if identity not in predictions:measured={'success':False,'score':0,'parse_ok':False,'error':'missing_prediction'}
        else:measured=grade_saved_answer(q,truth,answer,config=config)
        results.append({**{k:q[k] for k in ['id','template_id','capabilities','scene_group','partition','input_mode','difficulty','condition']},**measured})
    by_cap=defaultdict(list)
    for row in results:
        for c in row['capabilities']:by_cap[c].append(row)
    summary={c:{'success_rate':sum(r['success'] for r in rows)/len(rows),'samples':len(rows),'scenes':len({r['scene_group'] for r in rows})} for c,rows in by_cap.items()}
    path=Path(directory)/'feedback.jsonl';path.write_text(''.join(json.dumps(row,ensure_ascii=False)+'\n' for row in results),encoding='utf8')
    access = current_access()
    if access is not None and bank is not None and partition in ('curriculum_dev', 'selection_dev'):
        from database.config import resolve_workspace_url
        from database.engine import engine_for
        from storage.access_documents import run_document_key, write_document

        write_document(engine_for(resolve_workspace_url(access.root_path)), access.scope,
                       run_document_key(path), 'development-feedback.json',
                       {'partition': partition, 'rows': results}, expected_revision=0, split_large=True)
    write_json(Path(directory)/'report.json',{'partition':partition,'by_capability':summary,'macro_success':sum(v['success_rate'] for v in summary.values())/len(summary),'errors':dict(Counter(r['error'] for r in results if r['error']))})
    return {'feedback':str(path),'report':str(Path(directory)/'report.json'),'partition':partition,'by_capability':summary}
