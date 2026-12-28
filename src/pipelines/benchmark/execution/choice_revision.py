"""Build a fresh question ledger from a verified choice or ordered-history collection."""
import json
import re
from pathlib import Path
from random import Random
from uuid import uuid4

from capabilities.dataset_authoring.collection_recovery import prepare_parameters
from capabilities.dataset_authoring.fixed_constraints import grid_route
from capabilities.dataset_authoring.ledger_input import ledger_rows, LEDGER_LIMIT
from capabilities.dataset_authoring.stock_scene_variants import target_history
from capabilities.dataset_authoring.quality import choice_shortcut_issues, validate_choice
from capabilities.dataset_authoring.question_writing import validate_spec
from capabilities.dataset_authoring.stock_route_variants import (
    local_instruction, minimum_cost_route, require_weighted_route_comparison, route_presentation,
)
from capabilities.task_catalog.execution_support import fixed_program
from service_access.access_scope import current_access, workspace_path
from storage.confined_files import open_write, read_bytes
from storage.file_versions import changed_sources
from pipelines.benchmark.execution.s4_revisions import checked_collection


PROGRAMS = {'C53-T01': grid_route, 'C53-T02': minimum_cost_route, 'C53-T03': local_instruction}
BIAS = {'option_identifier_shortcut', 'option_position_shortcut'}


def choice_revision_available(issues):
    return any(row.get('template_id') in {*PROGRAMS, 'C74-T03'} and (
        row.get('check') in BIAS or row.get('check') in ('review_finding', 'answer_instructions')
        and row.get('recovery') == 'revise_question_evidence') for row in issues)


def _ordered_history(row, expected):
    """Replace only the alternatives for an already certified public history."""
    params, spec = row['parameters'], row['question_spec']
    if (row['provenance'].get('native_episode_id') or spec.get('parameter_bindings') != params
            or target_history(params) != expected):
        raise ValueError('Automatic history revision requires an unchanged public oracle and answer')
    options = spec['options']
    ids = [option.partition(':')[0].strip() for option in options]
    if (not 2 <= len(ids) <= 8 or len(set(ids)) != len(ids)
            or any(':' not in option or not re.fullmatch(r'[\w.-]+', key)
                   for option, key in zip(options, ids))):
        raise ValueError('History alternatives require distinct labeled options')
    text = '\n'.join([spec['stem'], *spec['context'], *spec['conditions'], spec['response']])
    if any(re.search(r'(?<!\w)' + re.escape(key) + r'(?!\w)', text) for key in ids):
        raise ValueError('History wording references candidate IDs. Supply an authored revision.')
    sequence = tuple(expected['sequence'])
    if len(sequence) > 64 or not all(re.fullmatch(r'[\w.-]+', value) for value in sequence):
        raise ValueError('History alternatives need unambiguous location IDs and a bounded sequence')
    # Preserve the visited locations, multiplicity and length. Exclude adjacent repeats
    # because the measurement collapses them before comparison.
    rng = Random(row.get('evidence_row_id') or row['row_id'])
    candidates = [sequence]
    alternative = sorted(sequence)
    for _ in range(256):
        rng.shuffle(alternative)
        if tuple(alternative) not in candidates and all(a != b for a, b in zip(alternative, alternative[1:])):
            candidates.append(tuple(alternative))
        if len(candidates) == len(ids):
            break
    if len(candidates) != len(ids):
        raise ValueError('Not enough distinct history alternatives. Supply an authored revision.')
    rng.shuffle(candidates)
    return {**spec, 'options': [key + ': ' + ' -> '.join(order) for key, order in zip(ids, candidates)]}


def _revision(row, expected, shuffle):
    tid = row['template_id']
    if (tid not in {*PROGRAMS, 'C74-T03'} or row.get('oracle_version') != fixed_program(tid)
            or not (row.get('evidence_row_id') or row.get('row_id')) or row.get('assets')
            or row.get('answer_selector') != '/_benchforge_derived_answer'
            or not row.get('_collection_admission', {}).get('oracle_executed')):
        raise ValueError('Automatic choice revision requires certified stock rows and derived answers')
    params = row['parameters']
    if tid == 'C74-T03':
        return _draft(row, _ordered_history(row, expected), params, expected, ordered=True)
    field = 'actions' if tid == 'C53-T03' else 'routes'
    candidates = params[field]
    spec = row['question_spec']
    if (not isinstance(candidates, dict) or spec.get('parameter_bindings') != params
            or PROGRAMS[tid](params) != expected):
        raise ValueError('The original route oracle and frozen answer must agree before revision')
    if tid == 'C53-T02':
        require_weighted_route_comparison(params)
    if tid == 'C53-T01' and isinstance(params['map'], dict) and (
            'obstacles' in params['map'] or 'room_bounds_xy' in params['map']):
        raise ValueError('Geometric constraints require a separate public evidence review')
    if len({json.dumps(v, sort_keys=True) for v in candidates.values()}) != len(candidates):
        raise ValueError('Duplicate candidate content requires an authored replacement question ledger')
    # Independent permutations preserve each entire candidate and never sample from the answer.
    ids = list(candidates)
    if shuffle:
        text = '\n'.join([spec['stem'], *spec['context'], *spec['conditions'], spec['response']])
        if any(re.search(r'(?<!\w)' + re.escape(key) + r'(?!\w)', text) for key in candidates):
            raise ValueError('The wording references candidate IDs. Supply an authored revision.')
        rng = Random(f"{tid}/{row.get('evidence_row_id') or row['row_id']}")
        rng.shuffle(ids)
        params = {**params, field: dict(zip(ids, candidates.values(), strict=True))}
    answer = PROGRAMS[tid](params)
    if candidates[expected['choice_id']] != params[field][answer['choice_id']]:
        raise ValueError('Revised public IDs would change the selected route or movement')
    public = route_presentation(tid, params)
    if shuffle:
        rng.shuffle(public['options'])
    revised = {**spec, 'options': public['options'], 'parameter_bindings': params}
    if tid == 'C53-T02':
        facts, = public['context']
        if facts not in revised['context']:
            revised['context'] = [*revised['context'], facts]
    if len(row['media']) == 1 and 'media_labels' in revised:
        revised['media_labels'] = ['Figure 1: Scene reference']
    return _draft(row, revised, params, answer)


def _draft(row, revised, params, answer, *, ordered=False):
    tid = row['template_id']
    # The accepted observation restores provenance, media and group membership.
    # Never copy the admission, answer path, cached truth or verification flags.
    draft = {key: row[key] for key in ('schema', 'row_id', 'item_id', 'template_id', 'protocol_id',
             'split', 'evidence_row_id', 'provided_information', 'reference_frame', 'history_access_mode',
             'oracle_version', 'measurement_variant', 'difficulty', 'step') if key in row}
    draft.update(parameters=params, question_spec=revised, derive_answer=True,
                 provenance={'kind': row['provenance']['kind'], 'derivation': {'oracle': row['oracle_version']}})
    if not row.get('evidence_row_id'):
        # Legacy complete sources bind media by exact task, revision and file list.
        draft['media'] = row['media']
        draft['provenance'] = {k: v for k, v in row['provenance'].items() if k != 'path'}
    template = {'id': tid, 'parameters': [], 'output_kind': 'choice'}
    if ordered:
        template.update(output_kind='ordered_ids', output_schema={'sequence': 'entity/frame ID array'})
    prepare_parameters(template, draft, authored_options=True)
    presentation = validate_spec(revised, params, len(row['media']))
    validate_choice(template, answer, presentation, parameters=params)
    return draft, presentation, answer


def _supports_repair(issue):
    if issue.get('template_id') == 'C74-T03':
        if issue.get('check') == 'answer_instructions':
            return issue.get('reason') == 'duplicate_options' and issue.get('recovery') == 'revise_question_evidence'
        contracts = {'duplicate_options'}
    else:
        if issue.get('check') in BIAS:
            return True
        contracts = {'missing_public_fact', 'ambiguous_evidence', 'measurement_mismatch'}
    return issue.get('check') == 'review_finding' and any(
        isinstance(finding, dict) and finding.get('contract') in contracts
        for finding in issue.get('findings') or ())


def write_choice_revision(workspace, documents, result, issues):
    """Read only the saved admitted collection. Publish no draft until all oracles agree."""
    reference = result.get('question_collection')
    if not reference:
        raise ValueError('Automatic choice revision requires the original S4 collection receipt')
    original = documents.load(reference)
    if not isinstance(original, dict):
        raise ValueError('Original question collection receipt is missing')
    receipt = checked_collection(documents, reference, original.get('submitted_evidence'))
    if not any(_supports_repair(issue) for issue in issues):
        raise ValueError('Automatic choice revision needs a formal shortcut, missing input or duplicate sequence')
    if current_access() and workspace_path('.') != workspace:
        raise PermissionError('Choice revisions must use the active workspace')
    source = Path(receipt['evidence'])
    if not source.resolve().is_relative_to(workspace):
        raise PermissionError('Frozen choice ledger is outside the workspace')
    rows = ledger_rows(source, receipt['evidence_version'])
    if not rows or len(rows) != receipt['items']:
        raise ValueError('The entire certified question ledger is required')
    targets = {issue.get('template_id') for issue in issues if _supports_repair(issue)}
    if len(targets) != 1 or any(row.get('template_id') not in targets for row in rows):
        raise ValueError('Mixed template shards require a scoped authored revision')
    shuffle = any(issue.get('check') in BIAS for issue in issues)
    drafts, questions, answers = [], [], {}
    for index, row in enumerate(rows):
        path = row['provenance']['path']
        if path not in receipt['source_versions']:
            raise ValueError('Choice answer is not part of the frozen source versions')
        expected = json.loads(read_bytes(workspace, path, limit=65536))['_benchforge_derived_answer']
        draft, presentation, answer = _revision(row, expected, shuffle)
        drafts.append(draft)
        questions.append({'item_id': index, 'template_id': row['template_id'],
                          'output_kind': 'ordered_ids' if 'sequence' in answer else 'choice',
                          'question_presentation': presentation})
        answers[index] = {'answer': answer}
    if changed_sources(receipt) or choice_shortcut_issues(questions, answers):
        raise ValueError('Frozen inputs changed or candidate bias remains. Submit a corrected question ledger.')
    content = ''.join(json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n' for row in drafts).encode()
    if len(content) > LEDGER_LIMIT:
        raise ValueError('Revised question ledger exceeds the supported size')
    destination = workspace / 'tasks' / 'choice-revisions' / (uuid4().hex + '.jsonl')
    with open_write(workspace, destination) as stream:
        stream.write(content)
    return str(destination)
