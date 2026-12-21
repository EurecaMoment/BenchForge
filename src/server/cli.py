import argparse
import json
import sys
import subprocess
from pathlib import Path
from storage.artifacts import read
from server.operations_runtime import Runtime
from server.operations import OPERATIONS
from server.operation_config import load_operation_config


def _operation_receipt(value):
    raw = json.dumps(value, ensure_ascii=False)
    if len(raw.encode('utf-8')) <= 1024 * 1024 or not value.get('artifact_dir'):
        return raw
    keys = ('operation_id', 'artifact_dir', 'state', 'run', 'run_id', 'plan', 'production_contract',
            'stage_review', 'stage', 'next', 'total_steps', 'error', 'waiting_shards',
            'repair_progress', 'executor_active', 'execution_state')
    receipt = {key: value[key] for key in keys if key in value}
    receipt['steps'] = {key: {'state': row.get('state')} for key, row in value.get('steps', {}).items()}
    receipt['result_path'] = str(Path(value['artifact_dir']) / 'result.json')
    receipt['result_in_artifact'] = True
    return json.dumps(receipt, ensure_ascii=False)


# 解析生产评测工具命令与 JSON 输入，在工作区运行操作并输出结构化结果。
def main():
    parser = argparse.ArgumentParser(description="BenchForge production and evaluation tools")
    parser.add_argument("tool", choices=["catalog", "status", "observe_retained_views", "plan", "model_infer", "habitat", "libero", "carla", "evidence", "build", "evaluate", *OPERATIONS])
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--config", default="config/benchforge.local.json"
                        if Path("config/benchforge.local.json").is_file() else None)
    parser.add_argument("--input", help="JSON request file; '-' reads stdin")
    args = parser.parse_args()
    request = json.load(sys.stdin) if args.input == "-" else read(args.input) if args.input else {}
    runtime = Runtime(args.workspace, load_operation_config(args.config))
    try:
        from service_access.access_scope import cli_access
        with cli_access(runtime.engine, runtime.root):
            print(_operation_receipt(runtime.call(args.tool, request)))
    except (ValueError, KeyError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        payload = {'error': str(error), 'workspace': str(runtime.root)}
        if isinstance(error, KeyError):
            payload.update(error=f'{args.tool} encountered an incomplete internal record: {error}',
                           code='INCOMPLETE_INTERNAL_RECORD', repair_owner='benchforge_service')
        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
    finally:
        runtime.close()


if __name__ == "__main__":
    main()
