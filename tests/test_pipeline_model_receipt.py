import json

from server.cli import _operation_receipt


def test_large_preflight_preserves_full_saved_receipt_and_reason_counts(tmp_path):
    source_versions = {f'/work/media/{i:04d}.json': ['source' * 300, i] for i in range(1000)}
    issues = [{'check': 'question_and_answer', 'template_id': 'C43-T01', 'item_id': f'q{i}',
               'record': i, 'issue': 'missing public attachment' if i < 950 else 'invalid display type'}
              for i in range(1000)]
    result = {'stage': 'S3', 'state': 'needs_evidence', 'preflight_only': True, 'ready': False,
              'required_items': 1000, 'items': 0, 'shortfall': {'C43-T01': 1000},
              'source_versions': source_versions, 'issues': issues, 'next': 'Preflight the corrected file.',
              'annotation_repair': {'source_kinds': ['program'], 'derivation_field': 'provenance.derivation',
                                    'templates': {'C43-T01': {'native_contract': ['complete']}}}}
    artifact = tmp_path / 'result.json'
    artifact.write_text(json.dumps(result))
    value = {'artifact_dir': str(tmp_path), 'operation_id': 'test', **result}

    assert json.loads(_operation_receipt(value))['result_in_artifact'] is True
    model = json.loads(_operation_receipt(value, model_receipt=True))

    assert model['full_receipt_in'] == str(artifact)
    assert model['shortfall'] == {'C43-T01': 1000}
    assert model['next'] == result['next']
    assert model['source_version_count'] == len(source_versions)
    assert model['issue_counts'] == {'question_and_answer': 1000}
    assert [(row['reason'], row['count'], row['sample']['item_id']) for row in model['issue_reasons']] == [
        ('missing public attachment', 950, 'q0'), ('invalid display type', 50, 'q950')]
    assert model['annotation_repair']['template_count'] == 1
    assert len(json.dumps(model)) < 4096
    assert json.loads(artifact.read_text()) == result
    assert value['source_versions'] == source_versions and value['issues'] == issues


def test_pipeline_status_preserves_step_state_stage_and_exact_small_issue(tmp_path):
    issue = {'check': 'parameters', 'issue': 'Missing input', 'details': {'required': ['evidence']}}
    result = {'stage': 'S3', 'source_versions': {'/work/frame.png': [512, 1]}, 'issues': [issue]}
    value = {'artifact_dir': str(tmp_path), 'state': 'needs_evidence',
             'steps': {'collection': {'state': 'needs_evidence', 'result': result}},
             'outputs': {'collection': result}}

    model = json.loads(_operation_receipt(value, model_receipt=True))

    step = model['steps']['collection']
    assert step['state'] == 'needs_evidence'
    assert step['result']['stage'] == 'S3'
    assert step['result']['source_version_count'] == 1
    assert step['result']['issues'] == [issue]
    assert model['outputs'] == {'collection': {'step_result': ['steps', 'collection', 'result']}}
    assert value['steps']['collection']['result']['source_versions'] == {'/work/frame.png': [512, 1]}


def test_many_nested_results_keep_all_step_states_and_the_active_repair(tmp_path):
    completed = {'state': 'completed', 'result': {'stage': 'S2', 'scenes': ['large' * 500] * 20}}
    repair = {'state': 'needs_evidence',
              'result': {'stage': 'S3', 'shortfall': {'C43-T01': 5}, 'next': 'Repair candidate evidence.'}}
    pilot = {'stage': 'S4', 'calibration_candidate': '/work/pilot/question-bank.json', 'dataset': '/work/s4'}
    value = {'artifact_dir': str(tmp_path), 'state': 'needs_evidence',
             'steps': {**{f'scene-{i}': completed for i in range(80)}, 'collection': repair,
                       'questions': {'state': 'completed', 'result': pilot}}}

    model = json.loads(_operation_receipt(value, model_receipt=True))

    assert model['receipt_details_omitted'] is True
    assert model['steps']['collection']['result'] == repair['result']
    assert model['steps']['scene-42'] == {'state': 'completed', 'result': {'stage': 'S2'}}
    assert model['steps']['questions']['result'] == pilot
    assert len(model['steps']) == len(value['steps'])
    assert model['full_receipt_in'] == str(tmp_path / 'result.json')


def test_model_receipt_keeps_shard_context_and_summarizes_durable_queue(tmp_path):
    queue = {'revision': 3, 'items': {f'step_{index}': {
        'state': 'completed', 'stage': 'S3', 'total_elapsed_seconds': 1.25,
    } for index in range(80)}}
    value = {'artifact_dir': str(tmp_path), 'state': 'running', 'ready_queue': queue,
             'active_shard_context': {'step_id': 'collection_2', 'stage': 'S3',
                                    'question_group_ids': ['group_2']}}

    model = json.loads(_operation_receipt(value, model_receipt=True))

    assert 'ready_queue' not in model
    assert model['ready_queue_summary']['counts'] == {'completed': 80}
    assert model['ready_queue_summary']['stage_elapsed_seconds'] == {'S3': 100.0}
    assert model['active_shard_context']['step_id'] == 'collection_2'
