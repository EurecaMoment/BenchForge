"""Compose scene authoring diagnostics with the selected capture adapter."""
from functools import partial
import json
from pathlib import Path

from capabilities.capture.capture_scope import capture_scope
from capabilities.scene_authoring.contracts.scene_design import previous_capture
from service_access.configuration import isaac_unified_settings
from capabilities.isaac_sim.scene_requirements import capture_requirement_issues
from capabilities.scene_authoring.program_submission import (
    inspect_program_submission,
    read_program_document,
    read_program_submission,
)
from capabilities.scene_authoring.validation.diagnostics import SceneDiagnostics
from capabilities.scene_authoring.validation.policy import resolve_execution_mode
from capabilities.scene_authoring.validation.preflight import inspect_program


NEW_DESIGN_GUIDANCE = (
    'Use the completed benchforge_layout task for this new production scene. Bind its design_task_id '
    'and saved S1 scene_design to both benchforge_scene_preflight and the final capture. A code-first '
    'reference-only receipt is valid when its original FLUX image and deferred-instance-analysis receipt exist.'
)


def has_code_first_reference(directory):
    directory = Path(directory) if directory is not None else None
    if directory is None:
        return False
    receipt_path = directory / 'layout_reference.json'
    image_path = directory / 'layout_reference.png'
    if not receipt_path.is_file() or not image_path.is_file():
        return False
    try:
        receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    return (isinstance(receipt, dict) and receipt.get('role') == 'design_reference_only'
            and receipt.get('gt_source') is False
            and isinstance(receipt.get('instance_analysis'), dict)
            and receipt['instance_analysis'].get('status') == 'deferred_until_first_scene_render')


# Supplement capability constraints supported by current native collection settings on generic program checks.
def inspect_capture_program(root, program, *, settings=None, capture_options=None,
                            reference_directory=None, reuse_reference_estimate=True,
                            check_design_binding=False, first_build_review_id=None, **options):
    assets = Path(root) / 'generated_assets'
    if settings:
        settings = isaac_unified_settings(settings)
    estimate_file = Path(reference_directory) / 'layout_estimate.json' if reference_directory else None
    estimate = (json.loads(estimate_file.read_text(encoding='utf-8'))
                if reuse_reference_estimate and estimate_file and estimate_file.is_file() else None)
    design_issues = []
    reviewed_authored_meshes = frozenset()
    if first_build_review_id:
        from capabilities.asset_generation.first_build_review import validate_review_program
        try:
            if reference_directory is None:
                raise ValueError('Provide the original Three.js design with its first-build review')
            reviewed_authored_meshes = validate_review_program(
                root, Path(reference_directory), first_build_review_id, program, prepare_imports=True)
        except (ValueError, FileNotFoundError) as error:
            design_issues.append(('first_build_review_mismatch', str(error)))
    issues = capture_requirement_issues(program, assets, settings)
    report = inspect_program(root, program, **options, additional_issues=issues,
                             reference_estimate=estimate, enforce_reference_assets=True,
                             reviewed_authored_meshes=reviewed_authored_meshes)
    if reviewed_authored_meshes:
        report['reviewed_mesh_bindings'] = {
            obj['id']: obj['asset_id'] for obj in program['objects']
            if obj['id'] in reviewed_authored_meshes and obj.get('kind') == 'mesh' and obj.get('asset_id')
        }
    brief = report.get('scene_brief')
    initial_scene = not (options.get('prior_scene_directory') or (brief and previous_capture(brief)))
    if reference_directory and initial_scene:
        receipt = Path(reference_directory) / 'layout_reference.json'
        binding = json.loads(receipt.read_text(encoding='utf-8')).get('scene_design') if receipt.is_file() else None
        if binding:
            source = binding['source']
            if (not brief or brief.get('plan_path') != source['path'] or brief.get('id') != source['scene_design_id']
                    or brief.get('plan_version') != binding['plan_version']):
                design_issues.append(('scene_design_reference_mismatch',
                                      'The layout and the SceneProgram must identify the same saved S1 plan version and scene design.'))
    if design_issues:
        diagnostics = SceneDiagnostics()
        diagnostics.issues = report['issues']
        diagnostics.skipped = report['skipped_checks']
        diagnostics.checked = report['checked']
        for code, message in design_issues:
            diagnostics.add(code, '/layout/design_task_id', message, basis='production_design')
        report.update(diagnostics.finish(program, enforced=report['enforced']))
    if report['passed'] and settings and settings.get('grpc'):
        from capabilities.isaac_sim.capture_contract import inspect_live_capture_service
        from capabilities.isaac_sim.scene_requirements import UnsupportedScene
        try:
            scope = capture_scope(program, capture_options) if capture_options is not None else None
            live = inspect_live_capture_service(program, settings, scope=scope, assets_root=assets)
        except UnsupportedScene as error:
            live = error.issues
        except (ValueError, OSError) as error:
            live = [{'code': 'service_contract_check_failed', 'path': '', 'message': str(error),
                     'basis': 'live_isaac_sim_schema', 'severity': 'error', 'blocking': True,
                     'repair_owner': 'service_configuration_or_adapter', 'retry_unchanged': False}]
        if live:
            # Retain original complete static diagnostics; service mismatches are explicitly handled by deployment/adapters and must not instruct the model to delete physical requirements.
            diagnostics = SceneDiagnostics()
            diagnostics.issues = [*report['issues'], *live]
            diagnostics.skipped = report['skipped_checks']
            diagnostics.checked = report['checked']
            report.update(diagnostics.finish(program, enforced=report['enforced']))
        status = 'compatible'
        if live:
            status = 'unavailable' if all(row.get('retry_unchanged') for row in live) else 'incompatible'
        report['service_contract'] = {'status': status,
                                      'source': 'SimulationService discovery', 'simulation_executed': False}
    return report


def _submission_reader(reference_directory, first_build_review_id):
    def read(root, path):
        if path is None:
            from capabilities.asset_generation.first_build_review import reviewed_program_document

            return reviewed_program_document(root, reference_directory, first_build_review_id)
        return read_program_document(root, path)
    return read


# Read and inspect external program submissions, injecting collection settings while preserving full diagnostic reports.
def inspect_capture_submission(root, source_path, *, execution_mode=None, settings=None,
                               capture_options=None, reference_directory=None, reuse_reference_estimate=True,
                               prior_scene_directory=None, first_build_review_id=None):
    return inspect_program_submission(root, source_path, execution_mode=execution_mode,
                                      document_reader=_submission_reader(reference_directory, first_build_review_id),
                                      inspector=partial(inspect_capture_program, settings=settings,
                                                        capture_options={} if capture_options is None else capture_options,
                                                        first_build_review_id=first_build_review_id, check_design_binding=True,
                                                        reference_directory=reference_directory,
                                                        reuse_reference_estimate=reuse_reference_estimate,
                                                        prior_scene_directory=prior_scene_directory))


# Require programs to return a normalized submission object after passing collection pre-checks.
def read_capture_submission(root, source_path, *, execution_mode=None, settings=None, capture_options=None,
                            reference_directory=None, reuse_reference_estimate=True, prior_scene_directory=None,
                            first_build_review_id=None):
    submission = read_program_submission(root, source_path, execution_mode=execution_mode, include_preflight=True,
                                         document_reader=_submission_reader(reference_directory, first_build_review_id),
                                         inspector=partial(inspect_capture_program, settings=settings, capture_options=capture_options,
                                             first_build_review_id=first_build_review_id, check_design_binding=True,
                                             reference_directory=reference_directory,
                                             reuse_reference_estimate=reuse_reference_estimate,
                                             prior_scene_directory=prior_scene_directory))
    report = submission.pop('preflight')
    if report.get('reviewed_mesh_bindings'):
        submission['reviewed_mesh_bindings'] = report['reviewed_mesh_bindings']
    if report.get('scene_brief'):
        from pipelines.scene_production.source_provenance import freeze_submission_selection
        selection = freeze_submission_selection(
            report['scene_brief'], submission['program'], root=root,
            prior_scene_directory=prior_scene_directory,
        )
        if selection is not None:
            if selection['status'] != 'verified':
                recovery = 'Reconcile the scene plan with the saved workbench selection before submitting.'
                if prior_scene_directory is None:
                    recovery = ('For a repair of an existing capture, use benchforge_refine with its exact '
                                'parent_task_id and source_revision. For a new scene, ' + recovery)
                raise ValueError('Scene source admission failed: ' + selection['reason'] + '. ' + recovery)
            submission['workbench_selection'] = selection
        brief = report['scene_brief']
        if brief.get('plan_path'):
            from service_access.resource_files import read_owned_resource

            raw, version = read_owned_resource(brief['plan_path'], limit=16 * 1024 * 1024)
            if version != brief['plan_version']:
                raise ValueError('The S1 plan changed during capture admission. Retry the current design.')
            plan = json.loads(raw)
            split = plan.get('inputs', {}).get('split')
            expected = (plan.get('requirement_contract') or {}).get('split')
            if expected and split and expected != split:
                raise ValueError('The S1 plan and requirement contract specify different partitions')
            if split or expected:
                if (split or expected) not in ('train', 'dev', 'test', 'sealed'):
                    raise ValueError('Invalid S1 capture partition')
                submission['plan_split'] = split or expected
        previous = previous_capture(brief)
        if previous:
            from service_access.resource_files import resolve_owned_resource
            prior = resolve_owned_resource(None, root, previous, must_exist=True)
            if prior.parent.parent == Path(root).resolve():
                submission['prior_scene_directory'] = str(prior)
        else:
            submission['new_scene_design'] = True
    return submission
