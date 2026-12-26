"""Dispatch workspace operations and record their artifacts."""
from capabilities.data_acquisition.evidence import import_evidence
from capabilities.data_acquisition.run_collector import collect
from capabilities.task_catalog.benchmark import catalog, overview
from storage.artifacts import write_json as write
from service_access.model_inference import annotation
from storage.workspace_jobs import WorkspaceJobs


class Runtime(WorkspaceJobs):
    # Directly handle overview and template catalog queries, delegating other requests to the workspace operation runtime.
    def call(self, tool, args):
        if tool == "catalog":
            section = args.get('section', 'overview')
            if section == 'templates':
                result = catalog({'limit': 10, **args})
                return {'templates': result['items'], 'total': result['total'],
                        'next_offset': result['next_offset'], 'source': result['source']}
            if section != 'overview':
                raise ValueError('section must be overview or templates')
            return overview()
        return super().call(tool, args)

    def _call(self, tool, args):
        if tool == 'observe_retained_views':
            from capabilities.isaac_sim.capture_receipts import observe_retained_batch
            from pipelines.scene_production.service import create_store

            def store():
                return create_store(self.config['artifacts'], self.config.get('harness'), self.config.get('database_url'))

            return observe_retained_batch(store, self.root, args['operation_id'], self.config)
        return super()._call(tool, args)

    # Dispatch collection, set building, evaluation, and model calls based on tool type, saving results in the current operation directory.
    def execute(self, tool, args, directory):
        from server.operations import OPERATIONS
        tool = {'build': 'import_dataset', 'evaluate': 'evaluate_imported'}.get(tool, tool)
        if tool in OPERATIONS:
            return OPERATIONS[tool](args, directory, self.config)
        if tool == "plan":
            write(directory / "brief.json", args)
            return {"brief": str(directory / "brief.json"), "next": "Choose sources and import evidence with import_dataset. Formal production uses pipeline_plan and pipeline_run."}
        if tool == "model_infer":
            return annotation(args, self.config)
        if tool in ("habitat", "libero", "carla"):
            return collect(tool, args, directory, self.config, self.root)
        if tool == "evidence":
            return import_evidence(args, directory)
        raise ValueError(f"Unknown capability: {tool}")
