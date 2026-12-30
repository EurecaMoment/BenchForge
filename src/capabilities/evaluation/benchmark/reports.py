"""Deterministic metrics, model-visible inference, diagnostics inputs and portable releases."""
from __future__ import annotations
import base64
import json
import math
import mimetypes
import os
import random
import re
import shutil
import stat
import time
import urllib.request
import zipfile
from collections import Counter
from collections import defaultdict
from pathlib import Path
if __package__:
    from storage.artifacts import read
    from storage.artifacts import rows
    from storage.artifacts import write
    from storage.artifacts import jsonl
    from storage.artifacts import unique
    from capabilities.dataset_authoring.portable_scoring import metric
else:
    from artifacts import read
    from artifacts import rows
    from artifacts import write
    from artifacts import jsonl
    from artifacts import unique
    from portable_scoring import metric


_INPUT_LIMIT = 512 * 1024 * 1024
_RECORD_LIMIT = 64 * 1024 * 1024
# Only these contract fields declare files. Provenance, prompts, commands and
# other strings must never cause the service to open a path.
_RESOURCE_FIELDS = frozenset({
    'media', 'image', 'image_path', 'image_paths', 'source_image', 'source_mask',
    'source_mesh', 'source_gaussian', 'raw_depth_path', 'depth_path', 'mask_path',
    'mesh_path',
})
_PROVENANCE_FIELDS = frozenset({'provenance', 'source_provenance', 'history'})


# Read the current service access scope; independently exported scoring scripts do not depend on the service runtime.
def _access():
    # The exported score.py intentionally runs with standard Python alone.
    if not __package__:
        return None
    from service_access.access_scope import current_access
    return current_access()


# Parse evaluation input paths, restricting them to trusted artifacts or authorized workspace files within the service context.
def _input_path(value, *, base=None):
    path = Path(value)
    if base is not None and not path.is_absolute():
        path = base / path
    if _access() is not None:
        from storage.operation_outputs import trusted_output_path
        if trusted_output_path(path):
            return path
        from service_access.access_scope import workspace_path
        return workspace_path(path)
    return path.absolute()


# Read input bytes within access scope and size limits, preserving direct read paths for trusted service artifacts.
def _input_bytes(path, *, limit=_INPUT_LIMIT):
    path = _input_path(path)
    access = _access()
    if access is not None:
        from storage.operation_outputs import trusted_output_path
        if not trusted_output_path(path):
            from storage.confined_files import read_bytes
            return read_bytes(access.root_path, path, limit=limit)
    with path.open('rb') as source:
        value = source.read(limit + 1)
    if len(value) > limit:
        raise ValueError('Evaluation input exceeds the configured byte limit')
    return value


# Read evaluation JSONL records, using restricted file reading when access scopes are present.
def _input_rows(path):
    if _access() is None:
        return rows(path)
    text = _input_bytes(path, limit=_RECORD_LIMIT).decode('utf-8-sig')
    return [json.loads(line) for line in text.splitlines() if line.strip()]


# Copy evaluation inputs within authorized scopes, rejecting symlink sources during independent execution.
def _copy_input(source, destination):
    source = _input_path(source)
    access = _access()
    if access is not None:
        from storage.operation_outputs import trusted_output_path
        if trusted_output_path(source):
            shutil.copyfile(source, destination)
            return
        from storage.confined_files import copy_input
        copy_input(access.root_path, source, destination, limit=_INPUT_LIMIT)
    else:
        if source.is_symlink():
            raise PermissionError('Symbolic links are not release inputs')
        shutil.copyfile(source, destination)


# Enumerate only regular file entries; do not traverse linked directories in reproduction packages.
def _bundle_files(root):
    """Enumerate only regular entries; never descend through a linked directory."""
    if root.is_symlink():
        raise PermissionError('Release directories cannot be symbolic links')
    for directory, folders, names in os.walk(root, followlinks=False):
        for name in folders:
            if (Path(directory) / name).is_symlink():
                raise PermissionError('Release directories cannot contain symbolic links')
        for name in names:
            path = Path(directory) / name
            if not stat.S_ISREG(path.lstat().st_mode):
                raise PermissionError('Release inputs must be regular files')
            yield path


# Write to the archive using verified file handles to avoid following symlinks during compression.
def _zip_tree(root, destination):
    """Hold file descriptors while archiving; ZipFile.write follows symlinks."""
    root = Path(root).absolute()
    with zipfile.ZipFile(destination, 'w', zipfile.ZIP_DEFLATED) as archive:
        for path in _bundle_files(root):
            if os.name == 'posix':
                from storage.confined_files import open_read
                stream = open_read(root, path)
            else:
                stream = path.open('rb')
            with stream as source, archive.open(path.relative_to(root).as_posix(), 'w') as output:
                shutil.copyfileobj(source, output, 1024 * 1024)


# Copy reproduction directories and explicitly declared external resources, rewriting portable references while preserving source fields.
def _reproduce_bundle(bundle, copied):
    bundle = _input_path(bundle)
    if not bundle.is_dir():
        raise ValueError('Reproduction bundle must be a directory')
    files = list(_bundle_files(bundle))
    copied.mkdir()
    for source in files:
        destination = copied / source.relative_to(bundle)
        destination.parent.mkdir(parents=True, exist_ok=True)
        _copy_input(source, destination)
    external = copied / 'inputs'
    external.mkdir(exist_ok=True)
    mapping = {}

    # Recursively resolve declared local resource paths, retaining remote references and original source metadata.
    def relocate(value, field='', descriptor=False):
        if field in _PROVENANCE_FIELDS:
            return value
        if isinstance(value, dict):
            return {key: relocate(child, field if field == 'image_paths' else key,
                                  field == 'resources') for key, child in value.items()}
        if isinstance(value, list):
            return [relocate(child, field, descriptor) for child in value]
        declared = field in _RESOURCE_FIELDS or descriptor and field in ('path', 'file')
        if not isinstance(value, str) or not declared or not value:
            return value
        # Remote references stay remote; packaging does not fetch them.
        if value.startswith(('http://', 'https://', 'data:')):
            return value
        path = Path(value)
        prefixed = value.replace('\\', '/').startswith(bundle.name + '/')
        source = _input_path(path, base=bundle.parent if prefixed else bundle)
        try:
            relative = source.relative_to(bundle)
        except ValueError:
            relative = None
        if relative is not None and '..' not in relative.parts:
            return relative.as_posix()
        # Scope validation and descriptor-relative copy apply even when JSON
        # declares a file outside the reproduction directory.
        key = str(source)
        if key not in mapping:
            destination = external / f'input_{len(mapping):06d}{source.suffix}'
            # Never overwrite an existing bundle input with a relocated file.
            while destination.exists():
                destination = destination.with_name('_' + destination.name)
            _copy_input(source, destination)
            mapping[key] = destination.relative_to(copied).as_posix()
        return mapping[key]

    for source in files:
        path = copied / source.relative_to(bundle)
        if path.suffix == '.jsonl':
            jsonl(path, [relocate(row) for row in rows(path)])
        elif path.suffix == '.json':
            write(path, relocate(read(path)))
    write(copied / 'relocation.json', {
        'external_files_copied': len(mapping),
        'note': 'Only declared media/resource fields are relocated. Other strings are inert provenance.',
    })


# Read unified string identity prioritizing question, generic record, or evaluation identifier.
def identity(row):
    value = row.get('item_id', row.get('id', row.get('eval_id', '')))
    if value is None or not str(value).strip():
        raise ValueError('Missing evaluation item identity')
    return str(value)


# Check uniqueness of questions and predictions and unknown identifiers, computing per-question scores and dimensional summaries.
def score_predictions(items,predictions,model='saved_predictions'):
    expected=unique([{**r,'id':identity(r)} for r in items])
    mapped=unique([{**r,'id':identity(r)} for r in predictions])
    if not expected:raise ValueError('Cannot evaluate an empty dataset')
    extra=set(mapped)-set(expected)
    if extra:raise ValueError(f'Unknown prediction IDs: {sorted(extra)}')
    scorer = metric
    if __package__:
        from capabilities.dataset_authoring.answer_scoring import score

        def scorer(item, prediction):
            return score(item, prediction, protocol='portable')['score']
    scored=[]
    for iid,item in expected.items():
        response=mapped.get(iid,{})
        prediction=response.get('prediction',response.get('answer'))
        effective=prediction.get('answer') if isinstance(prediction,dict) and set(prediction)=={'answer'} and item.get('metric_id')!='json_field_accuracy' else prediction
        explicit = 'prediction' in response or 'answer' in response
        null_answer = item.get('metric_id', 'exact_match') == 'exact_match' and item.get('answer') is None
        present=iid in mapped and explicit and (effective is not None or null_answer) and (not isinstance(effective,str) or bool(effective.strip()))
        scored.append({'id':iid,'item_id':iid,'model':model,'prediction':prediction,
            'score':scorer(item,prediction) if present else 0.0,'present':present,
            'template_id':item.get('template_id',item.get('template','unspecified')),
            'source':item.get('source',item.get('source_name',item.get('scene','unspecified'))),
            'capability_tags':item.get('capability_tags',item.get('capabilities',[])),
            'difficulty':item.get('difficulty_level','unspecified')})
    # Aggregates average scores and missing counts for a set of questions.
    def aggregate(values):return {'items':len(values),'score':sum(v['score'] for v in values)/len(values),
                                  'missing':sum(not v['present'] for v in values)}
    groups={}
    for key in ('template_id','source','difficulty','capability_tags'):
        grouped=defaultdict(list)
        for row in scored:
            vals=row[key] if isinstance(row[key],list) else [row[key]]
            for value in vals:grouped[str(value)].append(row)
        groups[key]={k:aggregate(v) for k,v in grouped.items()}
    return {'model':model,'overall':aggregate(scored),'groups':groups,'scores':scored,
            'error_taxonomy':{'missing':sum(not r['present'] for r in scored),
                'incorrect':sum(r['present'] and r['score']==0 for r in scored),
                'partial_credit':sum(0<r['score']<1 for r in scored)}}


# Read questions and saved predictions, outputting per-question scoring files and metric summaries.
def evaluate(args,directory,config):
    items=_input_rows(args['items'])
    result=score_predictions(items,_input_rows(args['predictions']),args.get('model','saved_predictions'))
    jsonl(directory/'score_items.jsonl',result.pop('scores'))
    write(directory/'metrics.json',result)
    return {**result,'scores':str(directory/'score_items.jsonl'),'metrics':str(directory/'metrics.json')}


# Extract only model-visible question text, media, options, and answer types from the question.
def public_row(row,media):
    question = row['question']
    presentation = row.get('question_presentation') or {}
    if 'assessment_input_contract' in presentation:
        from capabilities.dataset_authoring.question_writing import question_text

        question = question_text(presentation)
    result={'id':identity(row),'question':question,'media':media}
    if row.get('template_id'):
        result['template_id'] = row['template_id']
    if row.get('options',row.get('choices')) is not None:result['choices']=row.get('options',row.get('choices'))
    result['answer_type']=row.get('answer_type','short_text')
    return result


# Separate public task media from private ground truth, generating independent scoring and reproduction packages.
def _assessment_packet_sources(row, items_path):
    from capabilities.dataset_authoring.assessment_input_contracts import (
        audit_packet, audit_wire_references, bind_presentation, contract_for_row,
        project_presentation, project_public_json, project_references, raw_references,
    )
    from capabilities.dataset_authoring.observation_inputs import row_files
    from capabilities.dataset_authoring.production import observation_bundles

    presentation = bind_presentation(row.get('question_presentation') or {}, row.get('template_id'))
    packet_row = {**row, 'question_presentation': presentation}
    contract = contract_for_row(packet_row)
    presentation, decisions = project_presentation(presentation, row.get('template_id'), packet_row)
    packet_row = {**packet_row, 'question_presentation': presentation}
    raw = raw_references(packet_row)
    projected, _ = project_references(packet_row, raw)
    wire_audit = audit_wire_references(packet_row, projected)
    if wire_audit and not wire_audit['passed']:
        raise ValueError('Candidate packet is missing contracted target inputs')
    audit = audit_packet(packet_row, raw)
    if audit and not audit['passed']:
        raise ValueError('Assessment input contract is missing required target evidence: '
                         + ', '.join(audit['missing_roles']))

    media_values = row_files(packet_row, 'media')
    asset_values = row_files(packet_row, 'assets')
    media_paths = [_input_path(value, base=items_path.parent) for value in media_values]
    asset_paths = [_input_path(value, base=items_path.parent) for value in asset_values]
    resolved = lambda value: _input_path(value, base=items_path.parent)
    bundles = list(observation_bundles(
        {**packet_row, 'media': [str(path) for path in media_paths],
         'assets': [str(path) for path in asset_paths]},
        resolved, _input_bytes,
    )) if projected else []

    asset_payloads = {}
    for reference, path, data, _linked in bundles:
        if reference['representation'] == 'public_json':
            role = reference.get('role') or __import__(
                'capabilities.dataset_authoring.assessment_input_contracts',
                fromlist=['input_role']).input_role(packet_row, reference)
            clean, _removed = project_public_json(data, role, contract)
            asset_payloads[reference['index']] = clean

    selected_assets = set()
    for reference in projected:
        if reference['source'] == 'assets':
            selected_assets.add(asset_paths[reference['index']].resolve())
    for _, _, _, linked in bundles:
        selected_assets.update(path.resolve() for path in linked)
    selected_asset_indices = [index for index, path in enumerate(asset_paths)
                              if path.resolve() in selected_assets]
    if contract:
        for index in selected_asset_indices:
            path = asset_paths[index]
            if path.suffix.lower() != '.json' or index in asset_payloads:
                continue
            child = json.loads(_input_bytes(path, limit=2 * 1024 * 1024))
            child_row = {'assets': [path.name]}
            child_ref = {'source': 'assets', 'index': 0,
                         'representation': 'public_json', 'label': path.name}
            role = __import__(
                'capabilities.dataset_authoring.assessment_input_contracts',
                fromlist=['input_role']).input_role(child_row, child_ref)
            asset_payloads[index], _removed = project_public_json(child, role, contract)
    asset_index = {old: new for new, old in enumerate(selected_asset_indices)}

    selected_media_indices = sorted({reference['index'] for reference in projected
                                     if reference['source'] == 'media'})
    media_index = {old: new for new, old in enumerate(selected_media_indices)}
    references = []
    for reference in projected:
        value = dict(reference)
        if value['source'] == 'media':
            value['index'] = media_index[value['index']]
        else:
            value['index'] = asset_index[value['index']]
        references.append(value)

    images = [{'source': reference['source'], 'index': reference['index'], 'label': reference['label']}
              for reference in references if reference['representation'] == 'image']
    old_labels = presentation.get('media_labels', ())
    projected_presentation = {
        **presentation,
        'observation_inputs': references,
        'image_display': {'evaluation': images, 'related': []},
        'media_labels': [old_labels[index] if index < len(old_labels) else f'Image {index + 1}'
                         for index in selected_media_indices],
    }
    return {
        'presentation': projected_presentation,
        'media_sources': [media_paths[index] for index in selected_media_indices],
        'asset_sources': [asset_paths[index] for index in selected_asset_indices],
        'asset_source_references': [asset_values[index] for index in selected_asset_indices],
        'asset_payloads': {
            new_index: asset_payloads[old_index]
            for new_index, old_index in enumerate(selected_asset_indices)
            if old_index in asset_payloads
        },
        'question': __import__(
            'capabilities.dataset_authoring.question_writing', fromlist=['question_text']
        ).question_text(projected_presentation),
        'contract': contract,
    }


def package(args,directory,config):
    directory.mkdir(parents=True,exist_ok=True)
    root=directory/'benchmark'
    pub=root/'public';private=root/'authority'
    (pub/'media').mkdir(parents=True);private.mkdir()
    items_path=_input_path(args['items'])
    source_items=_input_rows(items_path);unique([{**r,'id':identity(r)} for r in source_items])
    public=[];gold=[]
    asset_roots, asset_copies, asset_checks = {}, {}, {}
    for i,row in enumerate(source_items):
        media=row.get('media',[row['image']] if row.get('image') else [])
        if isinstance(media,str):media=[media]
        presentation = row.get('question_presentation') or {}
        contract_row = {**row, 'question_presentation': presentation}
        from capabilities.dataset_authoring.assessment_input_contracts import contract_for_row

        assessment_contract = contract_for_row(contract_row)
        packet = None
        if assessment_contract:
            packet = _assessment_packet_sources(contract_row, items_path)
            presentation = packet['presentation']
            media_paths = packet['media_sources']
        else:
            media_paths = [_input_path(value, base=items_path.parent) for value in media]
        relocated=[]
        for j,source in enumerate(media_paths):
            if source.suffix.lower() not in ('.png','.jpg','.jpeg','.webp','.bmp','.gif','.mp4','.wav'):
                raise ValueError('Public media must not contain privileged arrays or label files')
            dest=pub/'media'/f'{i:06d}_{j}{source.suffix.lower()}'
            _copy_input(source,dest);relocated.append(dest.relative_to(pub).as_posix())
        published = public_row(row, relocated)
        if packet:
            published['question'] = packet['question']
            from capabilities.dataset_authoring.production import copy_public_assets, packaged_public_media

            import tempfile

            with tempfile.TemporaryDirectory(prefix='benchforge-assessment-input-') as staging:
                staging_root = Path(staging)
                asset_paths = []
                for asset_index, (source, reference) in enumerate(
                        zip(packet['asset_sources'], packet['asset_source_references'])):
                    relative = Path(reference)
                    if relative.is_absolute() or '..' in relative.parts:
                        relative = Path('assets') / f'source_{asset_index}' / Path(reference).name
                    staged = staging_root / relative
                    staged.parent.mkdir(parents=True, exist_ok=True)
                    if asset_index in packet['asset_payloads']:
                        staged.write_text(
                            json.dumps(packet['asset_payloads'][asset_index], ensure_ascii=False, indent=2) + '\n',
                            encoding='utf-8')
                    else:
                        shutil.copy2(source, staged)
                    asset_paths.append(str(staged))
                published['assets'] = copy_public_assets(
                    {'assets': asset_paths, 'question_spec': presentation}, pub,
                    asset_roots, asset_copies, asset_checks)
            published['question_presentation'] = {
                key: presentation[key] for key in (
                    'image_display', 'observation_inputs', 'media_labels', 'assessment_input_contract',
                ) if key in presentation
            }
            packaged_public_media([published], pub)
        elif {'image_display', 'observation_inputs'} & presentation.keys():
            from capabilities.dataset_authoring.production import copy_public_assets, packaged_public_media
            from capabilities.dataset_authoring.observation_inputs import references, row_files

            references(row)
            asset_paths = [str(_input_path(value, base=items_path.parent)) for value in row_files(row, 'assets')]
            published['assets'] = copy_public_assets(
                {'assets': asset_paths, 'question_spec': presentation}, pub, asset_roots, asset_copies, asset_checks)
            published['question_presentation'] = {key: presentation[key] for key in
                ('image_display', 'observation_inputs', 'media_labels') if key in presentation}
            packaged_public_media([published], pub)
        public.append(published)
        gold.append({**row,'id':identity(row),'media':['../public/'+p for p in relocated]})
    jsonl(pub/'items.jsonl',public);jsonl(private/'items.jsonl',gold)
    shutil.copyfile(Path(__file__),root/'score.py')
    source = Path(__file__).resolve().parents[3]
    for module in (source/'storage/artifacts.py', source/'storage/json_io.py', source/'service_access/processes.py',
                   source/'capabilities/dataset_authoring/portable_scoring.py'):
        shutil.copyfile(module, root/module.name)
    if args.get('bundle'):
        _reproduce_bundle(args['bundle'],root/'reproduce')
    (root/'README.md').write_text('''# Portable benchmark

`public/` is the only model-visible input. `authority/` contains answers and audit data.

Score saved predictions (standard Python only):

    python -X utf8 score.py --items authority/items.jsonl --predictions predictions.jsonl --out metrics.json

Each prediction is `{"id":"...","answer":"..."}`. Missing predictions score zero; duplicate/unknown IDs are rejected.

When supplied, `reproduce/` contains the caller's reproduction bundle and copied inputs. Keep it private during model inference.
''',encoding='utf-8')
    _zip_tree(pub,directory/'benchmark-public.zip')
    _zip_tree(root,directory/'benchmark-complete.zip')
    return {'public_package':str(directory/'benchmark-public.zip'),'complete_package':str(directory/'benchmark-complete.zip'),
            'public':str(pub),'authority':str(private),'count':len(public)}


def _model_content(row, root, config, *, interactive=False, answer_contract=None):
    if answer_contract is None and row.get('output_kind') and row.get('output_schema'):
        answer_contract = row
    instruction = '' if interactive else (
        '\nReturn only the option key for a choice question (e.g. A), a number for a numeric question, '
        'or the requested JSON array/object. Do not include reasoning.')
    if answer_contract is not None and not interactive:
        from capabilities.dataset_authoring.answer_contracts import validate_contract_declaration

        schema = validate_contract_declaration(answer_contract)['output_schema']
        instruction = ('\nReturn only one JSON object using these fields: ' +
                       json.dumps(schema, ensure_ascii=False) + '\nOmit commentary and code fences.')
        if answer_contract['output_kind'] == 'choice':
            instruction += '\nUse the selected key, for example {"choice_id":"A"}.'
        elif answer_contract['output_kind'] == 'label':
            from capabilities.dataset_authoring.legacy_answers import canonical_label

            labels = [canonical_label(answer_contract.get('base_template_id', row.get('template_id', '')), value)
                      for value in (row.get('question_presentation') or {}).get('options', [])]
            labels = [label for label in labels if re.fullmatch(r'[a-zA-Z0-9_-]+', label)]
            if labels:
                instruction += '\nAllowed labels are ' + json.dumps(labels) + '.'
    presentation = row.get('question_presentation') or {}
    from capabilities.dataset_authoring.assessment_input_contracts import contract_for_row

    contract = contract_for_row(row)
    model_row = row
    if contract:
        from capabilities.dataset_authoring.assessment_input_contracts import project_presentation
        from capabilities.dataset_authoring.question_writing import question_text

        presentation, _ = project_presentation(presentation, row.get('template_id'), row)
        model_row = {**row, 'question_presentation': presentation, 'question': question_text(presentation)}
    request_row = public_row(model_row, [])
    if interactive:
        request_row.pop('answer_type', None)
    if answer_contract is not None and not interactive:
        request_row['answer_type'] = answer_contract['output_kind']
    content = [{'type': 'text', 'text': json.dumps(request_row, ensure_ascii=False) + instruction}]
    if contract or 'observation_inputs' in presentation or 'image_display' in presentation:
        from capabilities.evaluation.benchmark.model_observations import build
        parts, inputs = build(row, root, config, _input_bytes, _input_path)
        return content + parts, inputs
    media = row.get('media', [])
    if isinstance(media, str):
        media = [media]
    inputs = []
    for index, value in enumerate(media):
        path = _input_path(value, base=root)
        mime = mimetypes.guess_type(path.name)[0] or 'image/png'
        data = base64.b64encode(_input_bytes(path)).decode()
        content.append({'type': 'image_url', 'image_url': {'url': f'data:{mime};base64,{data}'}})
        inputs.append({'file': value, 'source': 'media', 'index': index, 'representation': 'image'})
    return content, inputs


def _nonfinite_action(value):
    raise ValueError(f'Action contains nonfinite numeric value {value}')


def _action_float(value):
    number = float(value)
    if not math.isfinite(number):
        _nonfinite_action(value)
    return number


class ModelOutputError(ValueError):
    """The endpoint returned a response without the required model answer."""


class IllegalModelAction(ModelOutputError):
    """An action decoded successfully but was refused by the environment."""


def _model_text(raw, responses):
    if responses:
        return ''.join(part.get('text', '') for item in raw.get('output', [])
                       for part in item.get('content', []) if part.get('type') == 'output_text').strip()
    return (raw['choices'][0]['message'].get('content') or '').strip()


def _model_answer(raw, responses, *, strict=False, allow_empty=False):
    answer = _model_text(raw, responses)
    if not answer:
        if allow_empty:
            return {}
        raise ModelOutputError('Model returned an empty answer; check reasoning/output token budget. Raw response retained.')
    try:
        return json.loads(re.sub(r'^```(?:json)?\s*|\s*```$', '', answer),
                          **({'parse_constant': _nonfinite_action, 'parse_float': _action_float} if strict else {}))
    except ValueError:
        return answer


def _unique_action_fields(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError(f'Repeated action field {name}')
        result[name] = value
    return result


def _feedback_action(raw, responses, controller):
    """Read one JSON action, retaining prose and formatting in the raw receipt."""
    text = _model_text(raw, responses)
    decoder = json.JSONDecoder(object_pairs_hook=_unique_action_fields,
                               parse_constant=_nonfinite_action, parse_float=_action_float)
    embedded = False
    try:
        try:
            action = decoder.decode(text)
        except json.JSONDecodeError:
            start = text.find('{')
            if start < 0 or text[:start].rstrip().endswith('['):
                raise
            action, end = decoder.raw_decode(text, start)
            if '}' in text[:start] or any(char in text[end:] for char in '{}'):
                raise ValueError('The reply contains more than one action candidate')
            embedded = True
    except ValueError as error:
        raise ModelOutputError('Return one complete JSON action object with unique fields') from error
    wrapped = isinstance(action, dict) and set(action) == {'action'} and isinstance(action['action'], dict)
    if wrapped:
        action = action['action']
    if not isinstance(action, dict):
        raise ModelOutputError('The feedback policy did not return an action object')
    from capabilities.task_catalog.interactive_programs import PIPE_IDS

    if controller == 'C70-T03' and action == {'action': 'STOP'}:
        return action, embedded or wrapped
    if controller in PIPE_IDS and (action.keys() != {'row', 'col', 'k'}
                                    or any(type(value) is not int for value in action.values())):
        raise ModelOutputError('Rotation requires integer fields row, col, k')
    return action, embedded or wrapped


def _model_request(messages, config, url, output, item_id, name, inputs, *, resume=False, allow_empty=False,
                   feedback_controller=None):
    responses = config.get('api') == 'openai-responses'
    receipt_path = output.with_suffix('.json')
    request = {'configured_model': config['model'], 'revision': config.get('revision'),
               'api': config.get('api', 'openai-completions'),
               'parameters': {'temperature': config.get('temperature', 0),
                              'max_tokens': config.get('max_tokens', 4096),
                              **config.get('parameters', {})},
               'messages': [{'role': message['role'],
                             'text': ([part['text'] for part in message['content'] if part.get('type') == 'text']
                                      if isinstance(message['content'], list) else [message['content']])}
                            for message in messages]}
    if resume and receipt_path.is_file():
        receipt = read(receipt_path)
        saved_request = receipt.get('request')
        if (receipt['id'] != item_id or receipt['model'] != name or receipt['observation_inputs'] != inputs
                or saved_request is not None and any(request.get(field) != value
                                                     for field, value in saved_request.items())):
            raise ValueError('Saved model response belongs to a different evaluation request')
        if feedback_controller is not None:
            return _feedback_action(receipt['response'], responses, feedback_controller)
        return _model_answer(receipt['response'], responses, strict=True, allow_empty=allow_empty)

    if responses:
        from service_access.model_inference import responses_payload
        body = responses_payload({'max_output_tokens': config.get('max_tokens', 4096),
                                  **config.get('parameters', {}), 'messages': messages}, config)
    else:
        body = {'model': config['model'], 'temperature': config.get('temperature', 0),
                'max_tokens': config.get('max_tokens', 4096), **config.get('parameters', {}),
                'messages': messages, 'stream': False}
    headers = {'Content-Type': 'application/json'}
    token = config.get('token') or os.environ.get(config.get('token_env', ''))
    if token:
        headers['Authorization'] = 'Bearer ' + token
    local = urllib.parse.urlsplit(url).hostname in ('localhost', '127.0.0.1')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if local else urllib.request.build_opener()
    retries = config.get('retries', 1)
    meter = config.get('_evaluation_meter')
    started = time.perf_counter()
    for attempt in range(retries + 1):
        try:
            http_request = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
            if meter is not None:
                meter['calls'] += 1
            with opener.open(http_request, timeout=config.get('timeout_seconds', 180)) as response:
                raw = json.load(response)
            break
        except urllib.error.HTTPError as error:
            if attempt == retries or not (error.code in (408, 425, 429) or 500 <= error.code <= 599):
                raise
        except (OSError, json.JSONDecodeError):
            if attempt == retries:
                raise
        time.sleep(1)
    receipt = {'id': item_id, 'model': name, 'response': raw, 'attempt': attempt, 'request': request,
               'seconds': round(time.perf_counter() - started, 3),
               'images_sent': sum(part.get('type') in ('image_url', 'input_image')
                                  for message in messages if isinstance(message['content'], list)
                                  for part in message['content']),
               'observation_inputs': inputs}
    write(output.with_name(output.name + f'_attempt_{attempt}.json'), receipt)
    if feedback_controller is not None:
        write(receipt_path, receipt)
        return _feedback_action(raw, responses, feedback_controller)
    answer = _model_answer(raw, responses, strict=resume, allow_empty=allow_empty)
    write(receipt_path, receipt)
    return answer


def _retained_prediction(row, gold, template, cfg, service, url, output, name, root, directory):
    from uuid import NAMESPACE_URL, uuid5
    from capabilities.dataset_authoring.retained_interaction import IllegalInteractionAction, public_contract
    from capabilities.evaluation.benchmark.protocol_scores import open_interaction
    from storage.operation_outputs import logical_path

    item_id = identity(row)
    key = uuid5(NAMESPACE_URL, str(logical_path(directory).resolve()) + '\0' + name + '\0' + item_id).hex
    contract = public_contract(gold['retained_interaction'])
    if row['interaction'] != {'schema': contract['schema'], 'protocol': template['id'],
                              'action_contract': contract}:
        raise ValueError('Public action contract differs from the retained execution contract')
    content, inputs = _model_content(row, root, cfg, interactive=True)
    episode = open_interaction(gold, template, directory=directory, config=service, execution_id=key)
    if 'long_horizon' in episode.declaration:
        from capabilities.evaluation.benchmark.long_horizon_model import run

        def request(parts, receipt_inputs, path, *, allow_empty=False):
            return _model_request([{'role': 'user', 'content': parts}], cfg, url, path,
                                  item_id, name, receipt_inputs, resume=True, allow_empty=allow_empty)

        try:
            score = run(episode, contract, content, inputs, request)
        except (OSError, ValueError, RuntimeError, KeyError):
            from capabilities.dataset_authoring.retained_records import read_record

            progress = episode.root / 'skills' / 'task-outcome.json'
            write(output.with_suffix('.json'), {'id': item_id, 'model': name, 'execution_id': key,
                                               'state': 'awaiting_resume',
                                               **({'task_progress': read_record(progress)} if progress.is_file() else {})})
            raise
        finally:
            episode.publish_model_receipts(output)
        write(output.with_suffix('.json'), {'id': item_id, 'model': name,
                                           'execution_id': key, 'long_horizon': score})
        return {'execution_id': key}
    result = episode.initial()
    try:
        while result['state'] == 'awaiting_action':
            obs = result['observation']
            version = obs['state_version']
            step = result['steps'] + 1
            from capabilities.dataset_authoring.assessment_input_contracts import project_interaction_observation

            feedback = {'contract': contract, 'step': step,
                        'observation': project_interaction_observation(obs, template['id'])}
            history_parts = []
            step_inputs = list(inputs)
            if template['protocol'].get('history_access_required'):
                history = episode.model_history(step, include_images=row.get('history_access_mode') == 'previous_observations')
                history = [{**turn, 'observation': project_interaction_observation(turn['observation'], template['id'])}
                           for turn in history]
                feedback['history'] = history
                for turn in history:
                    observation = turn['observation']
                    image = observation.pop('image_png_base64', None)
                    if image is not None:
                        history_parts.extend([
                            {'type': 'text', 'text': f"Observation before action {turn['step']}"},
                            {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + image}},
                        ])
                        step_inputs.append({'representation': 'image', 'source': 'native_history',
                                            'physics_tick': observation['physics_tick'],
                                            'state_version': observation['state_version']})
            step_inputs.append({'representation': 'image', 'source': 'native_feedback',
                                'physics_tick': obs['physics_tick'], 'state_version': version})
            for prior_invalid in range(2):
                feedback['previous_action_invalid'] = bool(prior_invalid)
                step_content = [*content, *history_parts,
                                {'type': 'text', 'text': json.dumps(feedback, ensure_ascii=False) +
                                 '\nReturn exactly one legal action as a JSON object.'},
                                {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + obs['image_png_base64']}}]

                def select(location):
                    return _model_request([{'role': 'user', 'content': step_content}], cfg, url, location,
                                          item_id, name, step_inputs, resume=True)

                action = episode.model_action(step, prior_invalid, select)
                try:
                    result = episode.step(action, step_index=step, expected_state_version=version)
                except IllegalInteractionAction:
                    if prior_invalid:
                        episode.terminate_invalid(action)
                        result = episode.initial()
                else:
                    break
    finally:
        episode.publish_model_receipts(output)
    receipt = episode.receipt()
    episode.finish()
    write(output.with_suffix('.json'), {'id': item_id, 'model': name, 'interaction': receipt})
    return {'execution_id': key}


def _prefix_prediction(row, gold, template, cfg, url, output, name, root):
    """Drive a replayable program one public observation at a time."""
    from capabilities.evaluation.benchmark.protocol_scores import interaction_step
    from capabilities.task_catalog.interactive_programs import controller_id

    declared = row.get('interaction') or {}
    world = None
    if template['output_kind'] == 'world_result':
        from capabilities.dataset_authoring.world_replay import WorldEpisode

        world = WorldEpisode.from_gold(gold, template)
        result = world.state()
        budget = world.max_actions
        if declared.get('max_actions') != budget:
            raise ValueError('Published action budget differs from the registered world')
    else:
        result = interaction_step(gold, template, [])
        budget = gold['parameters'].get('budget')
    if declared.get('protocol') != template['id'] or declared.get('initial_observation') != result['observation']:
        raise ValueError('Published initial observation does not match the execution program')
    if type(budget) is not int or budget < 1:
        raise ValueError('Feedback execution requires a positive declared action budget')
    content, inputs = _model_content(row, root, cfg, interactive=True)
    actions, turns = [], []
    item_id = identity(row)
    controller = controller_id(template)
    if parameters := cfg.get('feedback_parameters', {}).get(controller):
        cfg = {**cfg, 'parameters': {**cfg.get('parameters', {}), **parameters}}
    meter = cfg['_evaluation_meter']
    instruction = '\nYou may reason as needed. Put exactly one JSON action object in your final answer.'
    from capabilities.task_catalog.interactive_programs import PIPE_IDS

    if world:
        instruction += (' Use "action" for the verb. For move, put the target in "destination".'
                        ' For other actions use the named argument from the public action list.')
    if controller in PIPE_IDS:
        instruction += (' Use integer fields row, col, k. Row and col are zero-based. '
                        'Select a cell with at least one port. k is 1, 2 or 3 clockwise quarter turns. '
                        'One quarter turn changes port p to (p+1) modulo 4.')
        if controller == 'C70-T03':
            instruction += ' After connecting the network, use {"action":"STOP"} as the final action.'
    for step in range(1, budget + 1):
        if result['state'] == 'completed':
            break
        feedback = {'observation': result['observation'], 'step': step, 'remaining_actions': budget - step + 1}
        if template['protocol'].get('history_access_required'):
            feedback['history'] = turns
        turn_path = output.with_name(f'{output.name}_step_{step:04d}')
        text = json.dumps(feedback, ensure_ascii=False, separators=(',', ':')) + instruction
        messages = [{'role': 'user', 'content': [*content, {'type': 'text', 'text': text}]}]
        try:
            action, normalized = _model_request(
                messages, cfg, url, turn_path, item_id, name, inputs,
                resume=True, feedback_controller=controller)
        except ModelOutputError:
            # Only fix the wire format. No transition or action budget has
            # been used, and the model sees the same public observation.
            if meter['format_retries']:
                raise
            meter['format_retries'] += 1
            retry_path = turn_path.with_name(turn_path.name + '_format_retry')
            correction = text + '\nThe previous reply could not be decoded. Send only your single final JSON action.'
            messages = [{'role': 'user', 'content': [*content, {'type': 'text', 'text': correction}]}]
            action, normalized = _model_request(
                messages, cfg, url, retry_path, item_id, name, inputs,
                resume=True, feedback_controller=controller)
        meter['normalized_actions'] += int(normalized)
        actions.append(action)
        try:
            updated = world.step(action) if world else interaction_step(gold, template, actions)
        except (KeyError, TypeError, ValueError) as error:
            raise IllegalModelAction(f'Interaction action was rejected: {error}') from error
        turns.append({'step': step, 'observation': result['observation'], 'action': action,
                      'response': updated['observation']})
        result = updated
    write(output.with_suffix('.json'), {'id': item_id, 'model': name, 'mode': 'feedback_steps',
                                      'turns': turns, 'terminal_state': result['state']})
    return {'answer': actions} if world else {'actions': actions}


# Send only whitelisted public fields to the configured model, recording predictions and failures for subsequent scoring.
def model_eval(args,directory,config):
    public=_input_rows(args['public_items'])
    # Construct allowlisted request rows even if caller accidentally passes audit items.
    configs=config.get('models',{})
    compare = 'baseline_model' in args or 'candidate_model' in args
    names=args.get('models') or ([args.get('baseline_model'), args.get('candidate_model')] if compare else None) or [name for name, spec in configs.items()
                                 if spec.get('evaluation', True) and spec.get('url') and spec.get('model')
                                 and 'python' not in spec and 'path' not in spec]
    if not names:raise ValueError('Configure named models or explicitly request baselines')
    if (not isinstance(names, list) or any(not isinstance(name, str) or name not in configs for name in names)
            or len(set(names)) != len(names)):
        raise ValueError('Select distinct, configured evaluation models')
    for name in names:
        cfg = configs[name]
        if not cfg.get('url') or not cfg.get('model'):
            raise ValueError(f'Model {name} must declare an HTTP API URL and model ID for evaluation')
        if cfg.get('api', 'openai-completions') not in ('openai-completions', 'openai-responses'):
            raise ValueError(f'Model {name} has an unsupported evaluation API: {cfg["api"]}')
    items_path = _input_path(args['public_items'])
    gold_rows = _input_rows(args['items']) if args.get('items') else []
    from capabilities.dataset_authoring.retained_interaction import RETAINED_SCHEMAS
    from capabilities.dataset_authoring.long_horizon import SCHEMAS as LONG_HORIZON_SCHEMAS
    from capabilities.evaluation.benchmark.model_observations import UnsupportedModelInput

    retained_schemas = RETAINED_SCHEMAS | LONG_HORIZON_SCHEMAS

    formal = bool(gold_rows) and all('scorer_id' in row and 'protocol_id' in row for row in gold_rows)
    official = formal and Path(args['items']).name == 'authority.jsonl'
    if ('calibration' in args or 'partition' in args or compare) and not official:
        raise ValueError('Select the formal authority.jsonl for partitioned evaluation or calibration')
    scoring_args, scope, sample_ids, calibration, comparison = {}, None, None, None, None
    if official:
        from capabilities.evaluation.benchmark.calibration_run import (
            model_reference, prepare_calibration, prepare_comparison, publish_calibration, publish_comparison,
        )
        from capabilities.evaluation.benchmark.protocol_scores import evaluation_scope

        scoring_args = {'dataset': str(_input_path(args['items']).parent),
                        **({'partition': args['partition']} if 'partition' in args else {})}
        if _access() is not None or 'partition' in args or 'calibration' in args or compare:
            scope = evaluation_scope(scoring_args, allow_pilot='calibration' in args)
            if compare:
                comparison = prepare_comparison(args, scope, items_path, configs, names)
            _, _, selected, development = scope
            allowed = selected.keys() if selected is not None else development
            if allowed is not None:
                indexed = unique([{**row, 'id': identity(row)} for row in public])
                if not allowed or not allowed <= indexed.keys():
                    raise ValueError('Public questions do not contain the authorized scoring cohort')
                calibration = prepare_calibration(args, scope, items_path, gold_rows, configs, names)
                sample_ids = set(calibration['items']) if calibration is not None else set(allowed)
                public = [row for row in public if identity(row) in sample_ids]
                gold_rows = [row for row in gold_rows if identity(row) in sample_ids]
                if {identity(row) for row in gold_rows} != sample_ids:
                    raise ValueError('Scoring authority does not match the selected public cohort')
            elif 'calibration' in args:
                raise ValueError('Calibration requires a registered audited development publication')
    retained = any((row.get('interaction') or {}).get('schema') in retained_schemas for row in public)
    if retained and (not formal or Path(args['items']).name != 'authority.jsonl'):
        raise ValueError('Retained interaction requires the corresponding formal authority.jsonl')
    if formal:
        from capabilities.evaluation.benchmark.protocol_scores import evaluation_templates

        templates = evaluation_templates(
            _input_path(args['items']).parent, {row['template_id'] for row in gold_rows},
            read_contract=lambda path: json.loads(_input_bytes(_input_path(path))),
            frozen=(_input_path(args['items']).parent / 'protocols.json').is_file(),
        )
        authority = unique([{**row, 'id': identity(row)} for row in gold_rows])
    results=[]
    for model_index, name in enumerate(names):
        cfg=configs[name];predictions=[];failures=[]
        api=cfg.get('api','openai-completions')
        responses=api=='openai-responses'
        suffix='/responses' if responses else '/chat/completions'
        url=cfg['url'].rstrip('/')
        if not url.endswith(suffix):
            url+=suffix if url.endswith('/v1') else '/v1'+suffix
        out = directory / f'model_{model_index}'

        def predict(index, row):
            response_path = out / f'response_{index:06d}'
            meter = {'calls': 0, 'format_retries': 0, 'normalized_actions': 0}
            request_config = {**cfg, '_evaluation_meter': meter}
            mode = 'one_shot'
            try:
                gold = authority[identity(row)] if formal else None
                template = templates[gold['template_id']] if gold is not None else None
                published_id = row.get('template_id', (row.get('interaction') or {}).get('protocol'))
                if template is not None and (published_id != template['id']
                                              or gold['protocol_id'] != template['protocol_id']):
                    raise ValueError('Model request item does not match its published protocol')
                if (row.get('interaction') or {}).get('schema') in retained_schemas:
                    mode = 'retained'
                    answer = _retained_prediction(row, gold, template, request_config, config,
                                                  url, response_path, name, items_path.parent, directory)
                elif gold is not None and (gold.get('scorer_id') == 'executed_actions'
                                           or (template['output_kind'] == 'world_result'
                                               and template['protocol']['interaction_required'])
                                           or gold.get('retained_interaction')):
                    mode = 'feedback_steps'
                    from capabilities.task_catalog.interactive_programs import SYMBOLIC_EPISODES, controller_id

                    if (gold.get('retained_interaction') or not row.get('interaction')
                            or (template['output_kind'] != 'world_result'
                                and controller_id(template) not in SYMBOLIC_EPISODES)):
                        raise UnsupportedModelInput('No compatible feedback driver for this public item')
                    answer = _prefix_prediction(row, gold, template, request_config, url,
                                                response_path, name, items_path.parent)
                elif row.get('interaction') or template is not None and template['protocol'].get('interaction_required'):
                    raise UnsupportedModelInput('Feedback requires the corresponding formal authority and driver')
                else:
                    content, inputs = _model_content(row, items_path.parent, cfg, answer_contract=template)
                    answer = _model_request([{'role': 'user', 'content': content}], request_config, url,
                                            response_path, identity(row), name, inputs)
                return True, {'id': identity(row), 'item_id': identity(row), 'answer': answer,
                              'model': name, 'execution_mode': mode, 'model_api_calls': meter['calls'],
                              **({key: meter[key] for key in ('format_retries', 'normalized_actions')}
                                 if mode == 'feedback_steps' else {})}
            except (OSError, ValueError, KeyError, RuntimeError) as exc:
                saved = read(response_path.with_suffix('.json')) if response_path.with_suffix('.json').is_file() else {}
                if isinstance(exc, UnsupportedModelInput):
                    kind = 'input_unsupported'
                elif isinstance(exc, IllegalModelAction):
                    kind = 'illegal_action'
                elif isinstance(exc, ModelOutputError):
                    kind = 'model_output'
                else:
                    kind = 'infrastructure'
                return False, {'id': identity(row), 'item_id': identity(row), 'error': str(exc),
                               'kind': kind, 'model': name, 'execution_mode': mode,
                               'model_api_calls': meter['calls'],
                               **({key: meter[key] for key in ('format_retries', 'normalized_actions')}
                                  if mode == 'feedback_steps' else {}),
                               **{key: saved[key] for key in ('execution_id', 'task_progress') if key in saved}}

        concurrency = cfg.get('evaluation_concurrency', 1 if retained else 4)
        if type(concurrency) is not int or concurrency < 1:
            raise ValueError('evaluation_concurrency must be a positive integer')
        started = time.perf_counter()
        if concurrency == 1 or len(public) < 2 or retained:
            outcomes = [predict(index, row) for index, row in enumerate(public)]
        else:
            from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
            from contextvars import copy_context
            from itertools import islice

            workers = min(concurrency, len(public))
            pending = iter(enumerate(public))
            outcomes = [None] * len(public)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                active = {pool.submit(copy_context().run, predict, index, row): index
                          for index, row in islice(pending, workers)}
                while active:
                    finished, _ = wait(active, return_when=FIRST_COMPLETED)
                    for future in finished:
                        outcomes[active.pop(future)] = future.result()
                    active.update({pool.submit(copy_context().run, predict, index, row): index
                                   for index, row in islice(pending, len(finished))})
        elapsed = round(time.perf_counter() - started, 3)
        calls = 0
        for ok, receipt in outcomes:
            (predictions if ok else failures).append(receipt)
            calls += receipt['model_api_calls']
        jsonl(out/'predictions.jsonl',predictions);jsonl(out/'failures.jsonl',failures)
        result={'model':name,'predictions':str(out/'predictions.jsonl'),'failures':str(out/'failures.jsonl'),
                'failed':len(failures),'completed':len(predictions),'evaluation_mode':'real_model'}
        result.update(model_api_calls=calls, inference_seconds=elapsed)
        if official:
            from capabilities.evaluation.benchmark.protocol_scores import evaluate as evaluate_protocol
            score = evaluate_protocol({**scoring_args,
                                       'predictions': str(out / 'predictions.jsonl'),
                                       'failures': str(out / 'failures.jsonl'), 'model': name,
                                       'model_ref': model_reference(cfg)}, out, config, model_api_calls=calls,
                                      prepared=scope, sample_ids=sample_ids, template_contracts=templates)
            result.update(scores=str(out / 'scores.jsonl'), per_template=score['per_template'])
        elif args.get('items'):
            score = score_predictions(gold_rows, predictions, name)
            jsonl(out / 'score_items.jsonl', score.pop('scores'))
            write(out / 'metrics.json', score)
            result.update(scores=str(out / 'score_items.jsonl'), overall=score['overall'])
        results.append(result)
    write(directory/'models.json',results)
    result = {'models': results, 'status': 'completed' if all(not r['failed'] for r in results) else 'incomplete'}
    if (scope is not None and scope[0] is not None
            and evaluation_scope(scoring_args, allow_pilot='calibration' in args)[0] != scope[0]):
        raise ValueError('Question bank changed during model evaluation')
    if calibration is not None:
        result['calibration'] = publish_calibration(directory, calibration, results)
    if comparison is not None:
        result['comparison'] = publish_comparison(directory, comparison, results)
    return result


# Run preference and random option baselines using only public options, saving predictions and scores.
def baselines(args,directory,config):
    items=_input_rows(args['items']);rng=random.Random(args.get('seed',42))
    results=[]
    for name in ('first_choice','random_choice'):
        preds=[]
        for row in items:
            choices=row.get('options',row.get('choices',{}))
            values=list(choices) if choices else []
            # Responders see only choices, never the gold answer.
            pred=(values[0] if name=='first_choice' else rng.choice(values)) if values else None
            preds.append({'id':identity(row),'answer':pred})
        score=score_predictions(items,preds,name)
        out=directory/name
        jsonl(out/'predictions.jsonl',preds);jsonl(out/'score_items.jsonl',score.pop('scores'))
        write(out/'metrics.json',score)
        results.append({'model':name,'scores':str(out/'score_items.jsonl'),'overall':score['overall']})
    return {'models':results,'evaluation_mode':'proxy','note':'Deterministic/random controls are not independent model respondents or empirical evidence of IRT validity.'}


# Merge unique model question scores to generate overall and stratified metric reports.
def report(args,directory,config):
    paths=args['scores'] if isinstance(args['scores'],list) else [args['scores']]
    matrix=[r for path in paths for r in _input_rows(path)]
    seen=set()
    for r in matrix:
        key=(r['model'],identity(r))
        if key in seen:raise ValueError(f'Duplicate model/item response {key}')
        seen.add(key)
    jsonl(directory/'score_matrix.jsonl',matrix)
    grouped=defaultdict(list)
    for row in matrix:grouped[row['model']].append(row)
    from capabilities.evaluation.benchmark.measurement import measurement_report, score_summary

    summary = {model: score_summary(values) for model, values in grouped.items()}
    measurement = measurement_report(grouped, identity, args.get('measurement_panels'))
    write(directory/'measurement.json', measurement)
    strata={}
    for model,model_rows in grouped.items():
        strata[model]={}
        for dimension in ('template_id','source','difficulty','capability_tags'):
            groups=defaultdict(list)
            for row in model_rows:
                values=row.get(dimension,'unspecified')
                for value in values if isinstance(values,list) else [values]:groups[str(value)].append(row)
            strata[model][dimension] = {key: score_summary(value) for key, value in groups.items()}
    write(directory/'stratified_metrics.json',strata)
    write(directory/'metrics.json',summary)
    text='# Evaluation report\n\n| Model | Items | Mean score | Missing |\n|---|---:|---:|---:|\n'
    for name, result in summary.items():
        mean = 'N/A' if result['mean_score'] is None else f"{result['mean_score']:.4f}"
        text += f"| {name} | {result['items']} | {mean} | {result['missing']} |\n"
    text+='\nScores describe this collection only. Proxy responders and small samples do not establish model ranking or diagnostic validity.\n'
    (directory/'report.md').write_text(text,encoding='utf-8')
    return {'report':str(directory/'report.md'),'matrix':str(directory/'score_matrix.jsonl'),
            'measurement':str(directory/'measurement.json'),'strata':str(directory/'stratified_metrics.json'),
            'models':summary}


if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument('--items',required=True);parser.add_argument('--predictions',required=True);parser.add_argument('--out',required=True)
    args=parser.parse_args()
    result=score_predictions(rows(args.items),rows(args.predictions));write(args.out,result)
    print(json.dumps(result['overall']))
