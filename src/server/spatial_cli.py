"""Run spatial data, curriculum, training and evaluation operations."""
import argparse
import json
import sys
from pathlib import Path
from capabilities.task_catalog.spatial import catalog
from capabilities.dataset_authoring.spatial.generation import generate
from capabilities.dataset_authoring.spatial.export import export
from capabilities.evaluation.spatial.evaluation import evaluate
from pipelines.spatial_learning.curriculum import curriculum
from pipelines.spatial_learning.training import train
from pipelines.spatial_learning.experiments import experiment
from server.training_monitor import monitor
from storage.workspace_jobs import WorkspaceJobs

OPERATIONS = {
    'spatial_catalog': catalog, 'spatial_generate': generate,
    'spatial_export': export, 'spatial_evaluate': evaluate,
    'curriculum': curriculum, 'spatial_train': train,
    'spatial_experiment': experiment, 'training_monitor': monitor,
}

class Runtime(WorkspaceJobs):
    def call(self, tool, args):
        if tool == 'spatial_train' and 'config' in args:
            args = {**args, 'training_config_path': args['config']}
            del args['config']
        return super().call(tool, args)

    # Dispatch spatial learning tool requests to registered operation implementations with configuration.
    def execute(self, tool, args, directory):
        if tool == 'spatial_generate':
            args = {**args, '_workspace': str(self.root)}
        return OPERATIONS[tool](args, directory, self.config)

# Parse spatial learning commands and JSON input, execute in the specified workspace, and output results.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('tool', choices=[*OPERATIONS, 'status'])
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--config')
    parser.add_argument('--input')
    args = parser.parse_args()
    request = json.load(sys.stdin) if args.input == '-' else json.loads(Path(args.input).read_text(encoding='utf8')) if args.input else {}
    from server.operation_config import load_operation_config
    config = load_operation_config(args.config)
    runtime = Runtime(args.workspace, config)
    try:
        from service_access.access_scope import cli_access
        with cli_access(runtime.engine, runtime.root):
            print(json.dumps(runtime.call(args.tool, request), ensure_ascii=False))
    finally:
        runtime.close()

if __name__ == '__main__':
    main()
