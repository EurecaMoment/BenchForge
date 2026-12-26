"""Historical replay for the November 2026 SpatialForge example migration."""
from copy import deepcopy
from collections import Counter
from datetime import datetime, timezone
import argparse
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))


class _HistoricLabels:
    """Exact labels in the archived source collection, for one-way migration."""

    ids_and_markers = "".join(map(chr, (21547, 23545, 35937, 32534, 21495, 26694, 19982, 26631, 35760, 28857)))
    ids_only = "".join(map(chr, (21547, 23545, 35937, 32534, 21495, 26694)))
    see_calibration = "".join(map(chr, (20844, 24320, 30456, 26426, 26631, 23450, 21345, 35265, 22270, 29255)))


def load_legacy_dependencies():
    import importlib.util

    missing = [name for name in ('rectify_example_records', 'public_scale', 'surface_oracle')
               if importlib.util.find_spec(name) is None]
    if missing:
        raise SystemExit('Historical migration requires the archived tooling: ' + ', '.join(missing))
    import rectify_example_records
    return rectify_example_records




# Return the current UTC time as an ISO-formatted string for use in migration and operation audit records.
def now():
    return datetime.now(timezone.utc).isoformat()


# Copy existing files to an audit backup directory before the first rewrite, leaving existing backups unchanged.
def keep(path):
    path = Path(path)
    if path.is_file():
        target = r.AUDIT / 'collection-before' / path.relative_to(r.ROOT)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)


# Preserve the original file backup first, then save new content via the example public write function.
def save(path, value):
    keep(path)
    r.write(path, value)


# Use SQLite backup interfaces to freeze run and stage review indexes, avoiding direct copying of active databases.
def snapshot_indexes():
    for name in ('runs.sqlite', 'stage-reviews.sqlite'):
        source = r.ROOT / name
        destination = r.AUDIT / 'collection-before' / name
        if source.is_file() and not destination.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(source) as original, sqlite3.connect(destination) as backup:
                original.backup(backup)


# Recompute template answers from preserved native scene, surface, and camera records, verify against legacy answers, and generate explicit measurement evidence.
def native_answers(records):
    """Produce annotations from the transported native scene, not copied GT."""
    import numpy as np
    from public_scale import camera_axes
    from surface_oracle import NativeSurfaceOracle
    extractor = r.load_extractor()
    context = {}
    for scene, task_id in r.SCENES.items():
        folder = r.EXAMPLE / 'runtime' / task_id / 'revision_0'
        evidence = r.read(folder / 'capture/evidence.json')
        objects = [json.loads(line) for line in (r.BENCH / 'annotations' / scene / 'objects.jsonl').read_text().splitlines() if line.strip()]
        props = [obj for obj in objects if not obj['structural']]
        for index, obj in enumerate(props, 1):
            obj['tag'] = f'{"ABC"[list(r.SCENES).index(scene)]}{index:02d}'
        bodies = [(obj['object_id'], evidence['entities'][obj['object_id']]['prim_path']) for obj in props]
        sizes, _ = extractor.frozen_body_sizes(str(folder / 'capture/scene.usdc'), bodies)
        for obj in props:
            assert np.allclose(obj['settled_center_m'], evidence['entities'][obj['object_id']]['settled_center'], atol=1e-8)
            assert np.allclose(obj['size_xyz_m'], sizes[obj['object_id']]['size_xyz_m'], atol=1e-7)
        context[scene] = {'folder': folder, 'evidence': evidence,
                          'objects': {obj['object_id']: obj for obj in props},
                          'cameras': {row['frame_id']: row for row in evidence['frames']},
                          'oracle': NativeSurfaceOracle(folder), 'items': {}}
    output = {}
    for row in records:
        original = r.read(row['provenance']['path'])
        private = original['private']
        ctx = context[private['scene']]
        objects = [ctx['objects'][key] for key in private['objects']]
        template = row['template_id']
        center = lambda obj: obj['settled_center_m']
        basis = 'native settled object centers and explicitly declared measurement rules'
        if template == 'C01-T01':
            value = round(math.dist(center(objects[0]), center(objects[1])), 2)
        elif template == 'C01-T02':
            measured = ctx['oracle'].measure_pair(objects[0]['object_id'], objects[1]['object_id'],
                                                  [ctx['cameras'][key] for key in private['oracle_views']])
            if not measured:
                raise ValueError('No native triangle-surface witness for ' + row['id'])
            value = measured[0]['answer_m']
            basis = 'native triangle surfaces and exact BVH closest-point measurement'
        elif template == 'C01-T03':
            value = round(math.dist(center(objects[0]), private['point_world']), 2)
        elif template == 'C03-T01':
            value = round(math.dist(center(objects[0]), ctx['cameras'][private['oracle_views'][0]]['camera']['position']), 2)
        elif template in ('C04-T01', 'C04-T02'):
            ordered = sorted(objects[1:], key=lambda obj: math.dist(center(objects[0]), center(obj)))
            value = ordered[0]['tag'] if template.endswith('T01') else [obj['tag'] for obj in ordered]
        elif template == 'C05-T01':
            axes, origin = camera_axes(ctx['cameras'][private['oracle_views'][0]]['camera'])
            depths = [-sum(axes[2][i] * (center(obj)[i] - origin[i]) for i in range(3)) for obj in objects]
            value = 'Same' if abs(depths[0] - depths[1]) <= row['parameters']['epsilon'] else 'Smaller' if depths[0] < depths[1] else 'Larger'
        elif template == 'C07-T02':
            value = round(max(objects[0]['size_xyz_m']) * 100, 1)
            basis = 'frozen native USD body-local geometry bounds, in centimetres'
        elif template == 'C09-T01':
            value = max(objects, key=lambda obj: max(obj['size_xyz_m']))['tag']
            basis = 'frozen native USD body-local geometry bounds'
        elif template == 'C11-T01':
            value = sum(math.dist(center(objects[0]), center(obj)) <= row['parameters']['radius'] for obj in objects[1:])
        else:
            raise ValueError('Unsupported example template: ' + template)
        assert value == original['answer'], 'Native measurement differs: ' + row['id']
        if template in ('C01-T01', 'C01-T02', 'C01-T03', 'C03-T01', 'C07-T02'):
            answer = {'value': value, 'unit': original['unit']}
        elif template in ('C04-T01', 'C09-T01'):
            answer = {'choice_id': value}
        elif template == 'C04-T02':
            answer = {'sequence': value}
        elif template == 'C05-T01':
            answer = {'label': value}
        else:
            answer = {'value': value}
        authority = r.read(r.BENCH / 'items/authority' / (row['id'] + '.json'))
        assert authority['public_reconstruction_validation']['verified'] is True
        output[row['id']] = {'answer': answer, 'original': original, 'objects': objects, 'context': ctx,
                             'measurement': {'basis': basis, 'objects': private['objects'],
                                             'views': private['oracle_views'],
                                             'native_scene': r.file_ref(ctx['folder'] / 'capture/scene.usdc'),
                                             'matches_retained_answer': True}}
        if len(output) % 10 == 0:
            print('native annotations rebuilt', len(output), '/100', flush=True)
    return output, context


# Update question stem, raw observations, annotation attachment descriptions, and answer output contract based on recalculation results.
def question(row, measured):
    original = measured['original']
    params = deepcopy(row['parameters'])
    for key, value in params.items():
        if isinstance(value, str):
            params[key] = value.replace(_HistoricLabels.ids_and_markers, 'See the matching attachment for IDs and markers').replace(_HistoricLabels.ids_only, 'See the matching attachment for object IDs')
    template = row['template_id']
    spec = deepcopy(row['question_spec'])
    prefix = 'Use the original images and the matching annotation files.'
    stems = {
        'C01-T01': lambda: f"{prefix} Estimate the straight-line distance between the geometric centers of {params['A']} and {params['B']}.",
        'C01-T02': lambda: f"{prefix} Estimate the shortest distance between the surfaces of {params['A']} and {params['B']}.",
        'C01-T03': lambda: f"{prefix} Estimate the straight-line distance from the geometric center of {params['A']} to marker point {params['P']}.",
        'C03-T01': lambda: f"{prefix} Estimate the straight-line distance from the camera optical center in Figure 1 to the geometric center of {params['object']}.",
        'C04-T01': lambda: f"{prefix} Select the object from public candidates with the closest geometric center distance to {params['anchor']}.",
        'C04-T02': lambda: f"{prefix} Arrange public candidate objects in ascending order of geometric center distance from {params['anchor']}.",
        'C05-T01': lambda: f"{prefix} Compare the optical axis depth of {params['A']} and {params['B']} in the camera coordinate system of Figure 1.",
        'C07-T02': lambda: f"{prefix} Estimate the longest edge of the local bounding box of {params['object']}.",
        'C09-T01': lambda: f"{prefix} Select the object whose local bounding box has the longer maximum edge, comparing {params['A']} and {params['B']}.",
        'C11-T01': lambda: f"{prefix} Count the number of objects among public candidates whose geometric center is within {params['radius']} meters of {params['anchor']}.",
    }
    spec['schema'] = 'benchforge.question-writing/v1'
    spec['stem'] = stems[template]()
    spec['context'] = [text.replace(_HistoricLabels.see_calibration, 'See the attached public camera calibration card') for text in spec['context']]
    spec['context'].insert(0, 'The figures show raw RGB images. Match each camera name to the corresponding annotated image and calibration card in the attachments.')
    spec['media_labels'] = [f'Figure {index + 1}: {frame} Raw RGB view. See the matching annotation for IDs and markers.'
                            for index, frame in enumerate(original['private']['views'])]
    spec['parameter_bindings'] = params
    answer = measured['answer']
    if template in ('C04-T01', 'C09-T01'):
        candidates = measured['objects'][1:] if template == 'C04-T01' else measured['objects']
        spec['options'] = [obj['tag'] + ': ' + obj['label'] for obj in candidates]
    if 'unit' in answer:
        spec['response'] = f"Return a JSON object with a numeric value field and the unit field set to \"{answer['unit']}\"."
    elif 'choice_id' in answer:
        spec['response'] = 'Submit a JSON object where choice_id is the public identifier of the selected object.'
    elif 'sequence' in answer:
        spec['response'] = 'Submit a JSON object where sequence is an array of public IDs sorted by distance from near to far.'
    elif 'label' in answer:
        spec['response'] = 'Return a JSON object with label set to "Smaller", "Larger", or "Same" for the optical-axis depth of the first object relative to the second.'
    else:
        spec['response'] = 'Return a JSON object with the number of matching objects as a nonnegative integer in the value field.'
    return params, spec


# Rebuild example annotations and evidence bindings after backing up old materials, re-execute scene acceptance, and record migration completion markers.
def migrate():
    _, store = r.setup()
    marker = r.AUDIT / 'collection-assets-rebuilt.json'
    if marker.exists():
        print(json.dumps(r.read(marker), ensure_ascii=False), flush=True)
        return
    snapshot_indexes()
    evidence_path = r.BENCH / 'evidence/evidence.calibrated-20261106.jsonl'
    records = [json.loads(line) for line in evidence_path.read_text().splitlines() if line.strip()]
    assert len(records) == 100
    measured, contexts = native_answers(records)
    from capabilities.task_catalog.benchmark import all_templates
    from capabilities.dataset_authoring.answer_contracts import validate_answer
    from capabilities.dataset_authoring.question_writing import validate_spec
    from capabilities.dataset_authoring.quality import validate_choice
    templates = {template['id']: template for template in all_templates()}
    for row in records:
        item = measured[row['id']]
        ctx = item['context']
        source = Path(row['provenance']['path'])
        params, spec = question(row, item)
        original_media = list(row['media'])
        row['media'] = [str(ctx['folder'] / 'capture' / (frame + '.png')) for frame in item['original']['private']['views']]
        row['assets'] = list(dict.fromkeys([*row.get('assets', []), *original_media]))
        row['parameters'], row['question_spec'] = params, spec
        row['provenance'].update(kind='simulation', path=str(ctx['folder'] / 'capture/evidence.json'),
                                 generator=str(Path(__file__).resolve()),
                                 annotation_source=str(source),
                                 annotation_phase='derived_after_native_capture', capture_repeated=False)
        row['answer_selector'] = '/collection_annotations/items/' + row['id'] + '/answer'
        row['admission_selector'] = '/collection_annotations/items/' + row['id'] + '/admission'
        row['selectors'] = {'answer': row['answer_selector'], 'admission': row['admission_selector']}
        validate_answer(templates[row['template_id']], item['answer'])
        presentation = validate_spec(spec, params, len(row['media']))
        validate_choice(templates[row['template_id']], item['answer'], presentation)
        entry = {'template_id': row['template_id'], 'answer': item['answer'],
                 'admission': deepcopy(item['original']['admission']),
                 'measurement': item['measurement'], 'annotation_source': str(source),
                 'raw_observations': row['media'], 'public_annotations': original_media,
                 'created_at': now(), 'capture_repeated': False}
        ctx['items'][row['id']] = entry
        updated_source = {**item['original'], 'answer': item['answer'], 'parameters': params,
                          'question_spec': spec, 'collection_source': row['provenance']['path'],
                          'answer_selector': row['answer_selector'], 'annotation_measurement': item['measurement']}
        save(source, updated_source)
        authority_path = r.BENCH / 'items/authority' / (row['id'] + '.json')
        authority = r.read(authority_path)
        authority.update(answer=item['answer'], source_version=r.file_ref(source),
                         media_versions=[r.file_ref(name) for name in row['media']],
                         asset_versions=[r.file_ref(name) for name in row['assets']],
                         native_measurement=item['measurement'])
        save(authority_path, authority)
    from capabilities.scene_authoring.validation.acceptance import capture_acceptance
    from storage.scene_jobs.metadata import tasks
    from sqlalchemy import select
    accepted = []
    for scene, ctx in contexts.items():
        folder = ctx['folder']
        native_path = folder / 'capture/evidence.json'
        original_version = r.file_ref(native_path)
        ctx['evidence']['collection_annotations'] = {
            'schema': 'benchforge.scene-annotations/v1', 'phase': 'derived_after_native_capture',
            'created_at': now(), 'capture_repeated': False, 'original_evidence_version': original_version,
            'method': str(Path(__file__).resolve()), 'items': ctx['items']}
        save(native_path, ctx['evidence'])
        review = r.read(folder / 'scene_review.json')
        receipt = capture_acceptance(store.root, r.read(folder / 'program.json'), r.read(folder / 'capture/report.json'),
                                     ctx['evidence'], review, folder / 'capture', execution_mode='production')
        if not receipt['passed']:
            raise ValueError('Rebuilt native annotation container did not pass scene acceptance: ' + str(receipt['issues']))
        save(folder / 'scene_acceptance.json', receipt)
        review['production_acceptance'] = receipt
        save(folder / 'scene_review.json', review)
        task_id = r.SCENES[scene]
        with store.repo.transaction() as connection:
            task = dict(connection.execute(select(tasks).where(tasks.c.id == task_id)).mappings().one())
            result = deepcopy(task['result'])
            result['scene_review'] = review
            connection.execute(tasks.update().where(tasks.c.id == task_id).values(result=result))
            store.repo.event(connection, task['run_id'], task_id, 'benchforge.example_native_annotations_rebuilt',
                             {'items': len(ctx['items']), 'capture_repeated': False,
                              'method': str(Path(__file__).resolve()), 'original_evidence_version': original_version})
        accepted.append({'task_id': task_id, 'revision': 0, 'annotations': len(ctx['items']), 'passed': receipt['passed']})
    keep(evidence_path)
    evidence_path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in records))
    save(marker, {'schema': 'benchforge.example-collection-rectification/v1',
                  'created_at': now(), 'items': len(records), 'scenes': accepted,
                  'per_template': dict(Counter(row['template_id'] for row in records)),
                  'original_media_unchanged': True, 'capture_repeated': False,
                  'media_contract': 'raw accepted RGB observations; annotated images and calibration cards are explicit public assets',
                  'annotation_contract': 'native measurements stored as explicit post-capture annotations in the accepted evidence record',
                  'evidence': str(evidence_path), 'production_receipt_pending': True})
    print(json.dumps(r.read(marker), ensure_ascii=False), flush=True)


# Record requests and database state for a local operation, saving the result or failure reason before returning the operation identity.
def recorded(tool, arguments, handler):
    from storage.operation_index import ensure_schema
    operation = uuid.uuid4().hex[:16]
    directory = r.EXAMPLE / 'operations' / operation
    directory.mkdir(parents=True)
    save(directory / 'request.json', {'tool': tool, 'arguments': arguments, 'time': now(),
                                     'context': {'session_id': r.SESSION, 'call_id': 'example-rectification-20261116'}})
    with sqlite3.connect(r.ROOT / 'runs.sqlite', timeout=30) as db:
        ensure_schema(db, r.ROOT)
        db.execute('INSERT INTO operations VALUES (?,?,?,?,?,?)',
                   (operation, tool, 'running', str(directory), None, r.SESSION))
    try:
        result = handler(directory)
        save(directory / 'result.json', result)
        with sqlite3.connect(r.ROOT / 'runs.sqlite', timeout=30) as db:
            db.execute("UPDATE operations SET state='completed' WHERE id=?", (operation,))
        return {'operation_id': operation, 'artifact_dir': str(directory), **result}
    except Exception as error:
        with sqlite3.connect(r.ROOT / 'runs.sqlite', timeout=30) as db:
            db.execute("UPDATE operations SET state='failed',error=? WHERE id=?", (str(error), operation))
        raise


# Restore the scenario's original partition based on frozen evidence, correcting only import records without re-partitioning existing samples.
def repair_partitions():
    """Correct imported default scene partitions to the frozen dataset split."""
    _, store = r.setup()
    from sqlalchemy import select
    from storage.scene_jobs.metadata import runs, tasks
    rows = [json.loads(line) for line in (r.BENCH / 'evidence/evidence.calibrated-20261106.jsonl').read_text().splitlines() if line.strip()]
    changes = []
    for task_id in r.SCENES.values():
        partitions = {row['split'] for row in rows if row['provenance']['task_id'] == task_id}
        assert len(partitions) == 1
        split = partitions.pop()
        with store.repo.transaction() as connection:
            task = dict(connection.execute(select(tasks).where(tasks.c.id == task_id)).mappings().one())
            saved = dict(connection.execute(select(runs).where(runs.c.id == task['run_id'])).mappings().one())
            unit = deepcopy(task['unit'])
            previous = unit['intent'].get('split')
            if previous == split:
                continue
            unit['intent']['split'] = split
            plan = deepcopy(saved['plan'])
            for intent in plan.get('intents', []):
                intent['split'] = split
            connection.execute(tasks.update().where(tasks.c.id == task_id).values(unit=unit))
            connection.execute(runs.update().where(runs.c.id == task['run_id']).values(plan=plan))
            change = {'task_id': task_id, 'previous_imported_default': previous, 'split': split,
                      'basis': 'frozen source evidence and original per-scene dataset allocation',
                      'existing_items_repartitioned': False}
            store.repo.event(connection, task['run_id'], task_id, 'benchforge.example_partition_record_corrected', change)
            changes.append(change)
    path = r.AUDIT / 'partition-record-correction.json'
    if changes or not path.exists():
        save(path, {'schema': 'benchforge.example-partition-record-correction/v1', 'created_at': now(), 'changes': changes})
    print(json.dumps(r.read(path), ensure_ascii=False), flush=True)


# Reuse saved control records, or generate a production plan from an accepted scenario and initiate the first-stage review.
def start():
    r.setup()
    if CONTROL.exists():
        print(json.dumps(r.read(CONTROL), ensure_ascii=False), flush=True)
        return
    assert (r.AUDIT / 'collection-assets-rebuilt.json').is_file()
    old = r.read(r.RUN / 'plan.json')
    from service_access.production_receipts import SceneReceipts
    receipts = SceneReceipts(CONFIG).require([{'task_id': task_id, 'revision': 0} for task_id in r.SCENES.values()])
    assessment = deepcopy(old['assessment'])
    assessment['scenes']['designs'] = [row['scene_design'] for row in receipts]
    inputs = deepcopy(old['inputs'])
    inputs.update(service_config=CONFIG, scene_sources=[{'task_id': task_id, 'revision': 0} for task_id in r.SCENES.values()])
    arguments = {'pipeline_id': 'data.capability', 'objective': old['objective'],
                 'assessment': assessment, 'inputs': inputs, 'selections': old['selections']}
    from pipelines.benchmark.design.planner import plan
    from pipelines.benchmark.design.plan_versions import activate
    from pipelines.reviews.service import gate

    # Generate a plan via the production planner, bind the current workspace, and register the first-stage review.
    def create(directory):
        # Draft through the production planner, then bind to the live repository
        # workspace; the artifacts themselves intentionally stay under example/.
        result = plan(arguments, directory)
        activate(r.ROOT, r.SESSION, result['plan'])
        saved = r.read(result['plan'])
        result['stage_review'] = gate(r.ROOT, r.SESSION, 'S1', saved['stage_review_key'], result['plan'])
        return result

    result = recorded('pipeline_plan', arguments, create)
    save(CONTROL, {'plan': result['plan'], 'run': str(NEW_RUN), 'session': r.SESSION,
                   'workspace': str(r.ROOT), 'plan_operation': result['operation_id'], 'created_at': now()})
    print(json.dumps({'control': r.read(CONTROL), 'stage_review': result.get('stage_review')}, ensure_ascii=False), flush=True)


# Review gate during the read phase; if continuation is allowed, run the next production segment and save compact progress.
def advance():
    r.setup()
    control = r.read(CONTROL)
    from pipelines.reviews.service import review
    status = review(r.ROOT, r.SESSION)
    if status.get('state') in ('paused', 'needs_input', 'check_failed'):
        result = {'state': status['state'], 'stage_review': status}
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return result
    if not status.get('can_continue'):
        result = {'state': 'waiting_user', 'stage_review': status}
        print(json.dumps({'state': result['state'], 'stage_review': {key: status.get(key) for key in
              ('stage', 'review_id', 'round_number', 'waits_completed', 'remaining_seconds', 'deadline')}}, ensure_ascii=False), flush=True)
        return result
    from pipelines.benchmark.execution.runner import run
    arguments = {'plan': control['plan'], 'run': control['run']}

    # Populate workspace and session identities for production runs and invoke the unified process executor.
    def execute(directory):
        return run({**arguments, '_workspace': str(r.ROOT), '_dsh_context': {'session_id': r.SESSION}}, directory)

    result = recorded('pipeline_run', arguments, execute)
    compact = {key: result[key] for key in ('operation_id', 'run', 'state', 'error', 'next', 'stage_review') if key in result}
    compact['steps'] = {key: {'state': value['state'], 'items': (value.get('result') or {}).get('items')}
                        for key, value in result.get('steps', {}).items()}
    save(r.AUDIT / 'production-latest.json', compact)
    display = deepcopy(compact)
    if display.get('stage_review'):
        display['stage_review'] = {key: compact['stage_review'].get(key) for key in
                                   ('stage', 'state', 'review_id', 'round_number', 'waits_completed', 'remaining_seconds')}
    print(json.dumps(display, ensure_ascii=False), flush=True)
    return compact


# Advance the production process within the forty-five-minute limit, wait according to the review deadline, and terminate upon reaching a terminal state or when human intervention is required.
def drive():
    deadline = time.monotonic() + 2700
    while time.monotonic() < deadline:
        result = advance()
        if result['state'] in ('completed', 'failed', 'paused', 'needs_input', 'check_failed', 'needs_evidence'):
            return
        review = result.get('stage_review') or {}
        delay = max(1, min(55, review.get('deadline', time.time() + 10) - time.time() + .5))
        time.sleep(delay)
    raise TimeoutError('Rectification driver stopped at its bounded runtime')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('migrate', 'partitions', 'start', 'advance', 'drive'))
    args = parser.parse_args()
    r = load_legacy_dependencies()
    CONFIG = str(r.ROOT / 'config/generated/benchforge-server.local.json')
    NEW_RUN = r.BENCH / 'work/production-rectified-20261116'
    CONTROL = r.AUDIT / 'production-control.json'
    {'migrate': migrate, 'partitions': repair_partitions, 'start': start, 'advance': advance, 'drive': drive}[args.phase]()
