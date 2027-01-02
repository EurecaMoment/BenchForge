import argparse
import json
import logging
import os
import sys
import subprocess
from pathlib import Path
from storage.artifacts import read
from server.operations_runtime import Runtime
from server.operations import OPERATIONS
from server.operation_config import load_operation_config
from server.pipeline_receipt import (MODEL_RECEIPT_BYTES, limited_pipeline_receipt, pipeline_model_receipt,
                                     reference_model_details)


def _operation_receipt(value, *, model_receipt=False):
    if model_receipt and value.get('artifact_dir'):
        rendered = pipeline_model_receipt(value)
        raw = json.dumps(rendered, ensure_ascii=False, separators=(',', ':'))
        if len(raw.encode('utf-8')) > MODEL_RECEIPT_BYTES:
            rendered = limited_pipeline_receipt(rendered)
        raw = json.dumps(reference_model_details(rendered), ensure_ascii=False, separators=(',', ':'))
    else:
        raw = json.dumps(value, ensure_ascii=False)
    if len(raw.encode('utf-8')) <= 1024 * 1024 or not value.get('artifact_dir'):
        return raw
    keys = ('operation_id', 'artifact_dir', 'state', 'run', 'run_id', 'plan', 'production_contract',
            'stage_review', 'stage', 'next', 'total_steps', 'error', 'waiting_shards',
            'repair_progress', 'executor_active', 'execution_state', 'decision', 'contract_rev', 'state_rev',
            'runner_start', 'checkpoint', 'due_at', 'failure_code', 'step')
    receipt = {key: value[key] for key in keys if key in value}
    if model_receipt and rendered.get('repair_actions'):
        receipt = {'repair_actions': rendered['repair_actions'], **receipt}
    receipt['steps'] = {key: {'state': row.get('state')} for key, row in value.get('steps', {}).items()}
    receipt['result_path'] = str(Path(value['artifact_dir']) / 'result.json')
    receipt['result_in_artifact'] = True
    return json.dumps(receipt, ensure_ascii=False)


# Parse production evaluation tool commands and JSON inputs, execute operations in the workspace, and output structured results.
def main():
    parser = argparse.ArgumentParser(description="BenchForge production and evaluation tools")
    parser.add_argument("tool", choices=["catalog", "status", "observe_retained_views", "plan", "model_infer", "habitat", "libero", "carla", "evidence", "build", "evaluate", *OPERATIONS])
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--config", default="config/benchforge.local.json"
                        if Path("config/benchforge.local.json").is_file() else None)
    parser.add_argument("--model-receipt", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--input", help="JSON request file; '-' reads stdin")
    args = parser.parse_args()
    if os.environ.get('BENCHFORGE_MANAGED_SUBPROCESS') == '1' and args.tool.startswith('pipeline_'):
        # USD initializes its shared worker pool on first use. Simultaneous CLI
        # processes otherwise each reserve up to the machine's full CPU count.
        os.environ.setdefault('PXR_WORK_THREAD_LIMIT', '4')
    request = json.load(sys.stdin) if args.input == "-" else read(args.input) if args.input else {}
    runtime = Runtime(args.workspace, load_operation_config(args.config))
    try:
        from service_access.access_scope import cli_access
        with cli_access(runtime.engine, runtime.root):
            value = runtime.call(args.tool, request)
            print(_operation_receipt(value, model_receipt=args.model_receipt and
                                     args.tool in {'pipeline_run', 'pipeline_status'}))
    except (AttributeError, TypeError) as error:
        if args.tool not in {'pipeline_plan', 'pipeline_run', 'stage_review'}:
            raise
        logging.getLogger(__name__).exception('Internal production error in %s', args.tool)
        payload = {'error': f'Execution exception in {args.tool} service ({type(error).__name__}). Preserve the original plan and artifacts; continue along the original run after the service is fixed.',
                   'code': 'PRODUCTION_SERVICE_ERROR', 'repair_owner': 'benchforge_service',
                   'retryable': False, 'workspace': str(runtime.root)}
        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1) from error
    except (ValueError, KeyError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        from capabilities.scene_library.operation_access import SceneOperationDenied

        payload = {'error': str(error), 'workspace': str(runtime.root)}
        if isinstance(error, SceneOperationDenied):
            payload.update(error.diagnostic())
        elif ('Sdf_CrateFile' in str(error) and 'Resource temporarily unavailable' in str(error)):
            payload.update(code='NATIVE_GEOMETRY_BUSY', repair_owner='benchforge_service',
                           retryable=True, next_action='Wait for native workers to free up, then resume the '
                           'same operation with its saved scene revisions. Keep the requested quotas.')
        elif isinstance(error, KeyError):
            payload.update(error=f'{args.tool} encountered an incomplete internal record: {error}',
                           code='INCOMPLETE_INTERNAL_RECORD', repair_owner='benchforge_service')
        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
    finally:
        runtime.close()


if __name__ == "__main__":
    main()
