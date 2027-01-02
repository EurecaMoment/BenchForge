"""Scene capture as an ordinary leased backend stage using native A100 jobs."""
from __future__ import annotations

import json
from contextlib import ExitStack, contextmanager
import logging
from storage.immutable_files import link_or_copy
import subprocess
import sys

from capabilities.capture.capture_scope import adaptive_view_samples, capture_scope
from capabilities.isaac_sim.authoring import compile_scene
from capabilities.isaac_sim.artifact_ack import acknowledge_published, prepare_acknowledgments
from capabilities.isaac_sim.evidence import (
    common_render_metadata, measured_entities, physics_summary, render_metadata, resolve_artifact, save_frame,
)
from capabilities.isaac_sim.exposure_preflight import (
    ExposurePreflightFailed, check_final_exposure, run_exposure_preflight, scene_targets,
)
from capabilities.isaac_sim.native_geometry import exported_entities, measure_support_surfaces
from capabilities.isaac_sim.native_intersections import candidate_pairs, measure_intersections
from capabilities.isaac_sim.recovery import RECOVERED_EXPORT_KEY
from capabilities.isaac_sim.view_execution import (capture_authored_views, default_hybrid_views, frozen_render_modes, frozen_view_execution)
from capabilities.isaac_sim.view_resolution import adaptive_render_plan
from capabilities.isaac_sim.incremental_capture import (
    previous_checkpoint, world_checkpoint, reusable_frames, restore_frames, save_checkpoint, reusable_geometry,
    check_reuse_renderer, committed_checkpoint, frame_artifacts, validate_native_render,
    source_visual_matches, visual_checkpoint,
)
from capabilities.scene_authoring.validation.evidence_versions import verify_admitted_program
from capabilities.scene_authoring.validation.incremental import file_version, mesh_versions, read_record, revision_changes
from capabilities.isaac_sim.scene_requirements import UnsupportedScene, validate_scene_requirements
from capabilities.isaac_sim.capture_contract import (
    checked_service_issues, capture_service_client, native_edit_arguments, native_import_arguments,
)
from capabilities.isaac_sim.asset_bundle import (
    capture_layer, scene_layer_dependencies, scene_upload_layers, split_large_layer,
    stage_texture_dependencies, upload_asset_bundle,
)
from capabilities.isaac_sim.compiled_upload import uses_shared_usd_upload
from capabilities.isaac_sim.appearance_evidence import appearance_evidence, observe_render_sources
from capabilities.scene_authoring.catalog.native_reference import (
    native_references, native_scale_ratios, native_scale_outside_policy,
)
from capabilities.isaac_sim.grpc.receipts import receipt_lock
from capabilities.isaac_sim.grpc.tasks import DurableTasks, request_id
from capabilities.isaac_sim.grpc.transport import document
from capabilities.isaac_sim.grpc.unified_transport import PROTOCOL
from service_access.configuration import capture_request_settings, isaac_config, isaac_unified_settings
from service_access.progress import record_progress
from service_access.request_context import check_cancelled
from storage.files import write_json
from storage.scene_jobs.capture_budget import CaptureBudgetExhausted


# Paginate native scene nodes, limiting total count and rejecting non-advancing cursors.
def _inspect(requests, identity):
    prims, cursor = [], None
    for page in range(100):
        _, result = requests.extension(f'inspect-{page}', 'scene.inspect',
            {'session_id': identity, 'limit': 2000, **({'cursor': cursor} if cursor else {})})
        prims.extend(result['prims'])
        if not result.get('has_more'):
            return prims
        next_cursor = result.get('next_cursor')
        if not next_cursor or next_cursor == cursor:
            raise ValueError('Isaac Sim returned a nonadvancing scene inspection cursor')
        cursor = next_cursor
    raise ValueError('Native scene inspection exceeds 200000 prims')


# Import native assets based on the compiled manifest and restore scene dimensions, poses, and physics settings via explicit edits.
def _native_imports(requests, identity, compiled):
    for index, item in enumerate(compiled['imports']):
        obj = item['object']
        _, imported = requests.extension(f'asset-{index}', 'asset.import',
                                         native_import_arguments(item, identity))
        # Admission checks either a configured source or an owned upload handle.
        source_size = item['catalog']['size']
        scale = native_scale_ratios(obj['size'], source_size)
        # Older retained receipts predate the source-size measurement.
        measured_size = imported.get('imported_size_m')
        if measured_size is not None:
            ratios = native_scale_ratios(measured_size, source_size)
            if native_scale_outside_policy(ratios):
                raise ValueError(
                    f"Imported geometry for {obj['id']} measures {measured_size} m; "
                    f"declared source dimensions are {source_size} m. Check USD units and up axis."
                )
        requests.extension(f'asset-pose-{index}', 'scene.edit',
            native_edit_arguments(obj, item['path'], identity, center=item['center'], scale=scale))
        compiled['entities'][obj['id']]['articulation_roots'] = imported.get('articulation_roots', [])


def _capture_render_arguments(settings, compiled):
    return {'size': settings.get('image_size', 1024),
            'spp': compiled['samples_per_pixel'], 'annotations': True}


def frozen_visual_source(attempt, previous, scope, threejs, review_id):
    """Use native RGB by default and resume every already frozen source unchanged."""
    visual_plan = attempt / 'threejs-capture.json'
    if visual_plan.is_file():
        if read_record(visual_plan)['review_id'] != review_id or threejs is None:
            raise ValueError('Frozen Three.js source differs from this capture attempt')
        return threejs
    path = attempt / 'rgb-source.json'
    saved = read_record(path)
    source = saved.get('source') if saved else ('native' if previous is not None else scope.get('rgb_source', 'native'))
    if source not in ('native', 'threejs'):
        raise ValueError('Frozen RGB source is invalid')
    if scope.get('rgb_source', source) != source:
        raise ValueError('Frozen RGB source changed within one capture attempt')
    if source == 'threejs':
        if threejs is None:
            raise ValueError('Three.js RGB requires the bound first-build review')
        if not scope['view_indices'] or scope.get('capture_frames'):
            raise ValueError('Three.js RGB requires settled camera views')
        write_json(visual_plan, {'review_id': review_id})
    if not saved and previous is None:
        write_json(path, {'source': source})
    return threejs if source == 'threejs' else None


# Restore access identity for queued tasks before compiling scenes, ensuring native handles are consumed by ownership even without HTTP context.
def _compile_for_task(store, task, program, settings, *, packed_meshes=None):
    """Restore queued ownership before consuming native handles without HTTP context."""
    if not native_references(program):
        return compile_scene(program, store.root / 'generated_assets', settings, packed_meshes=packed_meshes)
    from service_access.task_access import task_access
    from service_access.access_scope import access_context
    access = task_access(store.repo.engine, task['id'])
    with access_context(access):
        return compile_scene(program, store.root / 'generated_assets', settings, packed_meshes=packed_meshes)


def _first_build_source(store, unit):
    intent = unit['intent']
    layout = intent.get('layout') or {}
    threejs = review = None
    if review_id := layout.get('first_build_review_id'):
        from capabilities.asset_generation.first_build_review import load_review
        from capabilities.asset_generation.layout import design_directory
        review = load_review(store, layout['design_task_id'], review_id)
        if descriptor := review.get('threejs_capture'):
            design = design_directory(store, layout)
            threejs = design / 'first_build_reviews' / review_id / 'threejs', descriptor
    return threejs, review_id, review


# Organize native scene creation, simulation, rendering, and downloads via persistent receipts, supporting cancellation and recovery after interruption.
def execute_capture(store, task, stop, *, config, client=None):
    from capabilities.isaac_sim.unified_capture import record_native_geometry

    publish_geometry = record_native_geometry(store, task)
    unit = task['unit']
    directory = store.directory(task['id'], unit['revision'])
    generation = unit.get('capture_generation', 0)
    attempt = directory / 'isaac_sim' / f'attempt_{generation}'
    with receipt_lock(attempt):
        check_cancelled(stop, 'capture admission')
        token = request_id(str(directory), f'capture-{generation}')
        destination = directory / 'capture'
        if (destination / 'report.json').is_file():
            report = json.loads((destination / 'report.json').read_text())
            if report.get('token') != token:
                raise ValueError('An immutable capture already exists for a different attempt')
            store.update(task['id'], state='READY', unit={**unit, 'phase': 'review', 'capture_token': token})
            acknowledge_published(attempt, destination, token, client)
            return
        program = json.loads((directory / 'program.json').read_text())
        service_settings = isaac_config(config)
        settings = capture_request_settings(service_settings)
        preview_settings = settings.pop('interactive_preview', None)
        intent = unit['intent']
        options = intent.get('capture_options')
        threejs, review_id, review = _first_build_source(store, unit)
        frozen_path = attempt / 'capture.json'
        previous = json.loads(frozen_path.read_text()) if frozen_path.exists() else None
        scope = capture_scope(program, options)
        if previous is not None and scope != previous.get('capture_scope'):
            # A pre-existing attempt keeps the options used to mint its native receipts.
            scope = capture_scope(program, options, use_program_sampling=False)
        # The formal native renderer supplies both RGB and its measured labels.
        # A first-build preview alone does not opt a capture into Three.js RGB.
        threejs = frozen_visual_source(attempt, previous, scope, threejs, review_id)
        adaptive = scope.get('resolution_policy') == 'adaptive'
        samples = adaptive_view_samples(scope) if adaptive else None
        denoise_rgb = scope.get('rgb_denoise', False)
        if denoise_rgb:
            from capabilities.isaac_sim.rgb_denoise import cpu_denoiser
            cpu_denoiser()
        prior_source, prior_checkpoint = previous_checkpoint(directory, unit['revision'])
        if (adaptive or threejs) and prior_source is None and intent.get('refine_task_id'):
            prior_source, prior_checkpoint = committed_checkpoint(
                store.directory(intent['refine_task_id'], intent['refine_revision']))
        mesh_inputs = mesh_versions(store.root, program)
        verify_admitted_program(directory, unit, program, mesh_inputs)
        mesh_checkpoint_path = attempt / 'mesh-versions.json'
        if not mesh_checkpoint_path.is_file():
            write_json(mesh_checkpoint_path, mesh_inputs)
        elif read_record(mesh_checkpoint_path) != mesh_inputs:
            raise ValueError('Frozen mesh inputs changed during native capture; use a new revision')
        if previous is not None and isinstance(previous.get('settings'), dict):
            previous['settings'] = capture_request_settings(previous['settings'])
            # The material adapter is part of the frozen attempt. A deployment
            # changes the default for newly compiled scenes only.
            if 'mesh_pbr_channels' in previous['settings']:
                settings['mesh_pbr_channels'] = previous['settings']['mesh_pbr_channels']
            else:
                settings.pop('mesh_pbr_channels', None)
        from capabilities.isaac_sim.unified_capture import try_unified
        default_mode = unit.get('default_view_render_mode')
        prior_delta = revision_changes(prior_checkpoint.get('program', {}), program,
                                      prior_checkpoint.get('mesh_versions'), mesh_inputs)
        camera_repair = bool(prior_checkpoint and not prior_delta['world_changed']
                             and (not prior_delta['dynamic_state'] or prior_checkpoint.get('dynamic_pose_verified')))
        use_snapshot = previous is not None or (
            not camera_repair and not default_hybrid_views(scope, default_mode))
        if use_snapshot and threejs is None and try_unified(store, task, stop, directory, attempt, program, settings, scope, token, previous,
                                        client=client, preview=bool(preview_settings and scope['view_indices'])):
            return
        historical = previous is not None and previous.get('protocol') == 'a100sim.v1.Simulator'
        if historical:
            settings.pop('unified_capture', None)
        else:
            settings = isaac_unified_settings(settings)
        validate_scene_requirements(program, settings=settings)
        frozen = {'program': program, 'capture_scope': scope, 'settings': settings,
                  'protocol': previous['protocol'] if historical else PROTOCOL, 'capture_token': token}
        if not historical:
            frozen['mode'] = 'persistent_scene'
            if previous is None or previous.get('per_view_integrators') is True:
                frozen['per_view_integrators'] = True
        if previous is None or previous.get('mesh_encoding') == 'typed_usdc':
            frozen['mesh_encoding'] = 'typed_usdc'
        if previous is not None and previous != frozen:
            raise ValueError('Frozen capture inputs/configuration changed; an explicit new attempt is required')
        if previous is None:
            write_json(frozen_path, frozen)
        record_progress(directory, 'isaac_sim_compiling_usd', protocol=PROTOCOL, mode='persistent_scene')
        packed_meshes = {} if 'mesh_encoding' in frozen else None
        compiled_path = attempt / 'compiled-inputs.json'
        if packed_meshes is not None and not native_references(program) and client is None and any(
            obj.get('kind') == 'mesh' or obj.get('metadata', {}).get('procedural_surface_asset')
            for obj in program['objects']
        ):
            from capabilities.isaac_sim.compile_worker import compiler_failure, load_compiled

            if not compiled_path.is_file() or not (attempt / 'scene.usdc').is_file():
                try:
                    subprocess.run([sys.executable, '-m', 'capabilities.isaac_sim.compile_worker',
                                    str(attempt), str(store.root / 'generated_assets')], check=True)
                except subprocess.CalledProcessError as error:
                    failure = compiler_failure(attempt)
                    if failure is None:
                        raise
                    issue = {'code': 'scene_compile_inputs_invalid', 'path': '', 'severity': 'error',
                             'blocking': True, 'message': failure['message'], 'retry_unchanged': False,
                             'basis': 'frozen_capture_inputs', 'repair_owner': 'scene_production',
                             'compile_failure': failure}
                    raise UnsupportedScene(issue['message'], issues=[issue]) from error
            compiled = load_compiled(compiled_path)
            upload_source = attempt / 'scene.usdc'
        else:
            compiled = _compile_for_task(store, task, program, settings, packed_meshes=packed_meshes)
            upload_source = capture_layer(attempt, compiled['usd'], packed_meshes)
        if not historical:
            compiled['samples_per_pixel'] = max(settings.get('samples_per_pixel', 256),
                                                (program.get('render_environment') or {}).get('samples_per_pixel', 0))
        if samples:
            compiled['samples_per_pixel'] = max(samples.values())
        if packed_meshes is not None:
            packed_meshes.clear()
        replacements = None
        if threejs:
            from capabilities.threejs.capture import capture_replacements

            replacements = capture_replacements(store.root, program, compiled, review)
        texture_files = stage_texture_dependencies(
            compiled.get('texture_dependencies', []), attempt)
        from capabilities.isaac_sim.upload_access import MAX_UPLOAD_BYTES
        transport_settings = service_settings if historical else isaac_unified_settings(service_settings)
        client_settings = {**settings, 'artifacts': transport_settings.get('artifacts', {})}
        own_client = client is None
        client = client or capture_service_client({'providers': {'IsaacSim4A100': client_settings}})
        try:
            if (attempt / 'scene-layered.usda').is_file():
                upload_source, layers = scene_upload_layers(upload_source, attempt)
            elif getattr(client, 'shared_upload_root', None) is not None:
                layers = scene_layer_dependencies(upload_source)
            else:
                layers = split_large_layer(upload_source, MAX_UPLOAD_BYTES)
            texture_files.extend(layers)
            upload_sizes = [(upload_source.name, upload_source.stat().st_size)]
            upload_sizes.extend((item['relative_path'], item['path'].stat().st_size) for item in texture_files)
            upload_sizes = [(name, size) for name, size in upload_sizes
                            if not uses_shared_usd_upload(client, name, size)]
            requests = DurableTasks(client, attempt / 'jobs', token, stop=stop,
                on_status=lambda job: record_progress(directory, 'isaac_sim_capture',
                    job_id=job.job_id, operation=job.operation, remote_state=document(job)['state'],
                    receipt=str(attempt / 'jobs')))
            capabilities = {}
            issues = checked_service_issues(client, compiled, scope, stop=stop, upload_sizes=upload_sizes,
                on_ready=capabilities.update, default_view_render_mode=default_mode,
                on_wait=lambda reason, delay: record_progress(directory, 'isaac_sim_waiting_for_worker',
                    reason=reason, retry_in_seconds=delay))
            if issues:
                raise UnsupportedScene('\n'.join(issue['message'] for issue in issues), issues=issues)
            modes = (frozen_render_modes(attempt, program, scope, capabilities, default_mode=default_mode)
                     if frozen.get('per_view_integrators') else None)
            if modes is not None:
                samples = {i: 1 if mode == 'hybrid' else
                           (samples[i] if samples is not None else compiled['samples_per_pixel'])
                           for i, mode in modes.items()}
            geometry_only_path = attempt / 'geometry-only-views.json'
            geometry_only_indices = set()
            capture_capability = next((row for row in capabilities.get('capabilities', [])
                                       if row['name'] == 'extension.scene.capture'), {})
            geometry_ready = capture_capability.get('details', {}).get('geometry_only_ready') is True
            if geometry_only_path.is_file():
                geometry_only_indices = set(read_record(geometry_only_path)['indices'])
            elif threejs and previous is None and modes is not None:
                if geometry_ready:
                    geometry_only_indices = {i for i, mode in modes.items() if mode == 'hybrid'
                                             and scope.get('view_render_modes', {}).get(str(i)) != 'path_trace'}
                write_json(geometry_only_path, {'indices': sorted(geometry_only_indices)})
            if geometry_only_indices and (not threejs or not modes or any(modes.get(i) != 'hybrid' for i in geometry_only_indices)):
                raise ValueError('Frozen geometry-only views lack a Three.js RGB source or hybrid camera mode')
            if geometry_only_indices and not geometry_ready:
                from capabilities.isaac_sim.unified_requirements import unified_service_error
                raise unified_service_error('Frozen capture is waiting for native geometry-only capability',
                                            path='/capture_options', retry=True)
            record_progress(directory, 'isaac_sim_uploading_usd', protocol=PROTOCOL,
                            mode='persistent_scene', file_count=1 + len(texture_files),
                            bytes=upload_source.stat().st_size +
                            sum(item['path'].stat().st_size for item in texture_files))
            source_ref = upload_asset_bundle(client, upload_source, attempt, texture_files, stop=stop)
            placement = 'hybrid' if default_hybrid_views(scope, default_mode) else None
            _, imported = requests.extension('import', 'asset.import',
                                             {'source': source_ref, 'path': '/World/Scene'},
                                             placement=placement)
            identity = imported['session_id']
            write_json(attempt / 'session.json', {'session_id': identity, 'capture_token': token})
            _native_imports(requests, identity, compiled)
            steps, dt = 180, 1 / 60
            physics_job, physics_result = requests.extension('settle', 'physics.step',
                {'session_id': identity, 'steps': steps, 'dt': dt})
            body_paths = [item['prim_path'] for item in compiled['entities'].values()
                          if item['dynamic'] and not item.get('articulation_roots')]
            _, observed = requests.extension('observe', 'world.observe',
                {'session_id': identity, 'bodies': body_paths, 'imu': False, 'contacts': False})
            views = scope['view_indices']
            physics = physics_summary(observed, steps, dt)
            prims = _inspect(requests, identity) if camera_repair or adaptive or threejs else None
            targets = scene_targets(directory)
            checkpoint = world_checkpoint(store.root, program, settings, compiled, attempt,
                                          physics, prims, mesh_inputs=mesh_inputs) if prims is not None else {}
            render_request = _capture_render_arguments(settings, compiled)
            entities, render_plan, resolutions = None, None, None
            if adaptive:
                entities = measured_entities(compiled, prims)
                render_plan = adaptive_render_plan(attempt, scope, program, compiled['cameras'], entities, modes=modes)
                resolutions = {view['index']: view['size'] for view in render_plan['views']}
                render_request['size'] = min(resolutions.values(), default=1024)
            elif modes is not None:
                render_plan = {'schema': 'benchforge.fixed-render/v1', 'views': [
                    {'index': i, 'camera': compiled['cameras'][i], 'size': render_request['size'],
                     'samples_per_pixel': samples[i], 'render_mode': modes[i]} for i in views]}
            reuse_path = attempt / 'frame-reuse.json'
            visual_indices = set()
            visual_matches = True
            if threejs:
                visual = visual_checkpoint(*threejs, review_id)
                if checkpoint and visual:
                    checkpoint['visual'] = visual
                visual_matches = source_visual_matches(prior_source, prior_checkpoint, visual)
                visual_indices = {i for i in views if scope.get('view_render_modes', {}).get(str(i)) != 'path_trace'}
            prior_reuse = read_record(reuse_path) if reuse_path.is_file() else None
            eligible = views
            if prior_reuse is not None:
                eligible = prior_reuse.get('indices') or []
            elif any((attempt / 'jobs').glob('views-*/request.json')):
                eligible = []  # Preserve durable request IDs for pre-existing full captures.
            retained = reusable_frames(prior_source, prior_checkpoint, checkpoint,
                                       [i for i in eligible if visual_matches or i not in visual_indices],
                                       compiled['cameras'], targets, resolutions=resolutions,
                                       spp=samples, denoise_rgb=denoise_rgb, frozen_subset=reuse_path.is_file(),
                                       render_mode=modes if modes is not None else 'path_trace',
                                       visual_indices=visual_indices, geometry_only_indices=geometry_only_indices)
            renderer_probes, checked = [], {}
            for mode in dict.fromkeys(modes.values() if modes is not None else [None]):
                for geometry_only in (False, True):
                    group = {i: row for i, row in retained.items() if (modes is None or modes[i] == mode)
                             and (i in geometry_only_indices) == geometry_only}
                    if not group:
                        continue
                    options = {**render_request, **({'render_mode': mode} if mode else {}),
                               **({'geometry_only': True} if geometry_only else {})}
                    confirmed, probe = check_reuse_renderer(requests, identity, observed.get('physics_tick'),
                                                            compiled['cameras'], group, options)
                    checked.update(confirmed)
                    if probe:
                        renderer_probes.append(probe)
            retained = checked
            # Freeze the subset before any native frame request. Resume its exact
            # request identities even if a source checkpoint changes mid-retry.
            reused_ids = sorted(retained)
            if prior_reuse is not None:
                expected = prior_reuse.get('indices')
                if expected is None or set(expected) != set(retained):
                    raise ValueError('Previously frozen camera reuse is no longer backed by native evidence')
            else:
                write_json(reuse_path, {'indices': reused_ids})
            new_views = [index for index in views if index not in retained]
            old_exposure = {row['camera_index']: row for row in prior_checkpoint.get('exposure', {}).get('views', [])}
            reuse_exposure = {index: old_exposure[index] for index in retained if index in old_exposure
                              and old_exposure[index].get('reason') is None
                              and old_exposure[index].get('camera') == compiled['cameras'][index]}
            from capabilities.scene_authoring.validation.visual_fidelity import active as check_visual_fidelity
            environment_program = program if (directory / 'scene_brief.json').is_file() and check_visual_fidelity(
                program, directory) else None
            def threejs_view(index, frame, *, geometry_witness=False):
                if threejs is None or scope.get('view_render_modes', {}).get(str(index)) == 'path_trace':
                    return None
                from capabilities.threejs.capture import render_settled

                project, descriptor = threejs
                return (*render_settled(project, descriptor, entities, frame, attempt, stop=stop,
                                        replacements=replacements, geometry_witness=geometry_witness), descriptor)

            @contextmanager
            def threejs_views(roster):
                """Build and load registered geometry once per resolution in a native camera window."""
                if threejs is None:
                    yield lambda index, frame: None
                    return
                from capabilities.threejs.capture import render_settled_batch
                project, descriptor = threejs
                groups = {}
                for index, frame in roster:
                    if index in visual_indices:
                        groups.setdefault(tuple(frame['resolution']), {})[index] = frame
                readers = {}
                with ExitStack() as stack:
                    for group in groups.values():
                        reader = stack.enter_context(render_settled_batch(
                            project, descriptor, entities, group, attempt, stop=stop, replacements=replacements))
                        readers.update({index: reader for index in group})
                    def read(index, frame):
                        return (*readers[index](index), descriptor) if index in readers else None
                    yield read

            if threejs and entities is None:
                entities = measured_entities(compiled, prims)

            exposure = run_exposure_preflight(requests, attempt, identity, observed.get('physics_tick'),
                compiled['cameras'], views, render_request, targets=targets,
                reused_rows=reuse_exposure, view_modes=modes, environment_program=environment_program,
                geometry_only_indices=geometry_only_indices,
                **({'visual_probe': threejs_view, 'visual_batch': threejs_views} if threejs else {}))
            if exposure and not exposure['passed']:
                try:
                    requests.extension('close', 'scene.close', {'session_id': identity, 'delete': False})
                except Exception:
                    logging.getLogger(__name__).warning('Could not close exposure-blocked scene %s',
                                                        identity, exc_info=True)
                raise ExposurePreflightFailed(exposure, attempt, directory)
            if preview_settings and views:
                from capabilities.isaac_sim.interactive_preview import start_preview
                start_preview(config, preview_settings, identity, compiled['cameras'][views[0]],
                              directory, generation)
            if prims is None:
                prims = _inspect(requests, identity)
                checkpoint = world_checkpoint(store.root, program, settings, compiled, attempt,
                                              physics, prims, mesh_inputs=mesh_inputs)
            incoming = attempt / 'capture'
            incoming.mkdir(exist_ok=True)
            frames = restore_frames(prior_source, incoming, retained) if retained else []
            native_jobs = [physics_job.job_id]
            geometry_export = None
            downloaded_jobs = list(exposure['job_ids']) if exposure else []
            downloaded_jobs.extend(renderer_probes)
            rendered_sources = dict(prior_checkpoint.get('rendered_sources', {})) if retained else {}
            if entities is None:
                entities = measured_entities(compiled, prims)
            native = {key: value for key, value in compiled['entities'].items() if not value.get('geometry_parts')}
            if native:
                job, exported = requests.extension('geometry', 'scene.export', {'session_id': identity, 'format': 'usd'})
                files = requests.download('geometry', job)
                downloaded_jobs.append(job.job_id)
                source_geometry = incoming / 'native_geometry.usdc'
                link_or_copy(resolve_artifact(exported['scene'], files), source_geometry)
                entities.update(exported_entities(source_geometry, native))
                native_jobs.append(job.job_id)
                if publish_geometry:
                    geometry_export = {'file': source_geometry.name, 'job_id': job.job_id}
            if new_views:
                check_cancelled(stop, 'native capture submission')
                try:
                    store.reserve_capture(task['id'], token, program,
                                          retained=(attempt / 'jobs' / 'views-0' / 'receipt.json').is_file())
                except CaptureBudgetExhausted:
                    try:
                        requests.extension('close', 'scene.close', {'session_id': identity, 'delete': False})
                    except Exception:
                        logging.getLogger(__name__).warning('Could not close budget-blocked native scene %s',
                                                            identity, exc_info=True)
                    raise
            frozen_views = frozen_view_execution(attempt, new_views, observed.get('frozen_authored_views'),
                                                 historical=historical)

            def capture_views():
                for window in capture_authored_views(
                        requests, identity, compiled['cameras'], new_views, render_request,
                        frozen=frozen_views, resolutions=resolutions, samples=samples, modes=modes,
                        geometry_only_indices=geometry_only_indices, yield_windows=True):
                    pending = []
                    for indices, job, captured, files in window:
                        if frozen_views and (captured.get('session_id') != identity
                                             or captured.get('physics_tick') != observed.get('physics_tick')):
                            raise ValueError('Isaac Sim returned a different frozen scene or physics tick')
                        downloaded_jobs.append(job.job_id)
                        if len(captured.get('frames', [])) != len(indices):
                            raise ValueError('Isaac Sim did not return every requested camera')
                        for index, frame in zip(indices, captured['frames']):
                            if frame['camera'] != compiled['cameras'][index]:
                                raise ValueError('Isaac Sim returned a different camera')
                            size = render_request['size'] if resolutions is None else resolutions[index]
                            sample_count = render_request['spp'] if samples is None else samples[index]
                            validate_native_render({**captured, **frame}, size, sample_count, adaptive=adaptive,
                                                   render_mode=modes[index] if modes is not None else 'path_trace',
                                                   geometry_only=index in geometry_only_indices)
                            observed_frame = {**render_metadata(frame, captured), **frame}
                            frame_file = incoming / f'view_{index}.json'
                            receipt_file = attempt / f'view_{index}-verified.json'
                            receipt = read_record(receipt_file)
                            frame_files = frame_artifacts(incoming, index)
                            frame_identity = {'job_id': job.job_id, 'camera': frame['camera'],
                                              'image': frame['image'], 'physics_tick': observed.get('physics_tick'),
                                              'visual_review': review_id if threejs else None}
                            saved = read_record(frame_file)
                            if (receipt.get('identity') == frame_identity
                                    and (saved.get('quality') or {}).get('native_view_qa_schema') == 'benchforge.native-view-qa/v2'
                                    and all(path.is_file() and not path.is_symlink()
                                            and receipt['files'].get(path.name) == file_version(path)
                                            for path in frame_files)):
                                frames.append(saved)
                            else:
                                pending.append((index, observed_frame, files, receipt_file, frame_identity))
                            observe_render_sources(rendered_sources, frame)
                        native_jobs.append(job.job_id)
                    with threejs_views([(index, frame) for index, frame, *_ in pending]) as visual_read:
                        for index, observed_frame, files, receipt_file, frame_identity in pending:
                            visual = visual_read(index, observed_frame)
                            saved = save_frame(observed_frame, files, index, program, incoming,
                                physics_tick=observed.get('physics_tick'), dt=observed.get('dt', dt),
                                denoise_rgb=denoise_rgb, visual=visual, targets=targets,
                                environment_program=environment_program,
                                visual_witness=(lambda: threejs_view(index, observed_frame, geometry_witness=True))
                                if visual is not None else None)
                            # Alignment can select native RGB after the thumbnail
                            # probe. Check that exact source before model review.
                            check_final_exposure(attempt, directory, [saved], compiled['cameras'])
                            if saved['quality']['passed']:
                                write_json(receipt_file, {'identity': frame_identity,
                                    'files': {path.name: file_version(path)
                                              for path in frame_artifacts(incoming, index)}})
                            frames.append(saved)
                    record_progress(directory, 'isaac_sim_capture', protocol=PROTOCOL,
                                    mode='persistent_scene', operation='scene.capture', job_id=window[-1][1].job_id,
                                    frames_done=len(frames), frames_total=len(views))
            if not frozen_views:
                capture_views()
            if scope['scene_export_requested']:
                export_key = RECOVERED_EXPORT_KEY if task['unit'].get('capture_export_key') == RECOVERED_EXPORT_KEY else 'export'
                job, exported = requests.extension(export_key, 'scene.export',
                                                  {'session_id': identity, 'format': 'usdz'})
                files = requests.download(export_key, job)
                downloaded_jobs.append(job.job_id)
                link_or_copy(resolve_artifact(exported['scene'], files), incoming / 'scene.usdc')
                geometry_export = {'file': 'scene.usdc', 'job_id': job.job_id}
                link_or_copy(resolve_artifact(exported['package'], files), incoming / 'scene.usdz')
                (incoming / 'scene.usda').write_text('#usda 1.0\n(subLayers = [@scene.usdc@])\n')
                native_jobs.append(job.job_id)
            parents = {obj.get('support') for obj in program['objects']}
            needs_mesh_support = any(identity in parents and (
                not value.get('geometry_parts') or any(part.get('shape') == 'mesh'
                    for part in value.get('geometry_parts', [])))
                for identity, value in compiled['entities'].items())
            intersection_pairs = list(candidate_pairs(entities, program))
            mesh_intersections = []
            if needs_mesh_support or intersection_pairs:
                if publish_geometry:
                    support_source = incoming / (geometry_export['file'] if geometry_export else 'native_geometry.usdc')
                else:
                    support_source = incoming / 'scene.usdc'
                    if not support_source.is_file():
                        support_source = incoming / 'native_geometry.usdc'
                if not support_source.is_file():
                    job, exported = requests.extension('support-geometry', 'scene.export',
                        {'session_id': identity, 'format': 'usd'})
                    files = requests.download('support-geometry', job)
                    downloaded_jobs.append(job.job_id)
                    link_or_copy(resolve_artifact(exported['scene'], files), support_source)
                    native_jobs.append(job.job_id)
                    if publish_geometry:
                        geometry_export = {'file': support_source.name, 'job_id': job.job_id}
                retained_support, retained_intersections = reusable_geometry(
                    prior_source, prior_checkpoint, program, mesh_inputs, entities, intersection_pairs)
                missing_support = {obj['id'] for obj in program['objects']} - retained_support.keys()
                support_measurements = measure_support_surfaces(
                    support_source, entities, program, child_ids=missing_support)
                for child, measurement in retained_support.items():
                    support_measurements[child] = {
                        **measurement, 'file': support_source.name,
                        'reused_from': measurement.get('reused_from') or {
                            'revision': prior_source.name, 'capture_token': prior_checkpoint['capture_token'],
                        },
                    }
                for child, measurement in support_measurements.items():
                    entities[child]['support_measurement'] = measurement
                pending_intersections = [pair for pair in intersection_pairs if pair not in retained_intersections]
                if pending_intersections:
                    record_progress(directory, 'isaac_sim_capture', protocol=PROTOCOL,
                                    mode='persistent_scene', operation='native_collision_verification',
                                    collision_pairs=len(pending_intersections))
                mesh_intersections = measure_intersections(
                    support_source, entities, pending_intersections, stop=stop)
                mesh_intersections.extend({
                    **measurement, 'file': support_source.name,
                    'reused_from': measurement.get('reused_from') or {
                        'revision': prior_source.name, 'capture_token': prior_checkpoint['capture_token'],
                    },
                } for measurement in retained_intersections.values())
            if frozen_views:
                _, snapshot = requests.extension('close', 'scene.close', {'session_id': identity, 'delete': False})
                if snapshot.get('session_id') != identity or not snapshot.get('closed') or not snapshot.get('retained'):
                    raise ValueError('Isaac Sim did not retain the frozen scene')
                capture_views()
            order = {f'view_{index}': i for i, index in enumerate(views)}
            frames.sort(key=lambda row: order[row['frame_id']])
            if retained:
                prior_jobs = read_record(prior_source / 'capture/evidence.json').get('job_ids', [])
                if not prior_jobs:
                    raise ValueError('Prior camera checkpoint lacks native capture jobs')
            inherited = ({row['frame_id']: row
                          for row in read_record(prior_source / 'capture/evidence.json').get('reused_frames', [])}
                         if retained else {})
            reused_frames = [inherited.get(row['frame']['frame_id']) or
                             {'frame_id': row['frame']['frame_id'], 'source_revision': row['source_revision'],
                              'source_token': row['source_token'], 'source_session_id': row['source_session_id'],
                              'source_job_ids': prior_jobs,
                              **({'source_task_id': prior_source.parent.name}
                                 if prior_source.parent != directory.parent else {})}
                             for row in retained.values()]
            render = common_render_metadata(frames)
            evidence = {'schema': 'benchforge.evidence/v1', 'truth_domain': 'synthetic_world',
                'origin': 'isaac_native', 'token': token, 'protocol': PROTOCOL, 'mode': 'persistent_scene',
                'session_id': identity, 'job_ids': native_jobs, 'physics': physics,
                'entities': entities, 'frames': frames, 'render_settings': render, 'capture_scope': scope,
                'reused_frames': reused_frames, 'native_mesh_intersections': mesh_intersections,
                **({'native_geometry_export': geometry_export} if geometry_export is not None else {}),
                **appearance_evidence(compiled, json.loads((attempt / 'asset.json').read_text()),
                                      prims, rendered_sources),
                'realism': {'mass_and_contact_properties': 'uncalibrated synthetic priors',
                            'sim2real_gap': 'not measured'},
                'interaction': {'validated': False, 'reason': 'no executable interaction requested', 'action_results': []}}
            report = {'token': token, 'status': 'captured', 'protocol': PROTOCOL, 'mode': 'persistent_scene',
                'renderable': all(frame['quality']['passed'] for frame in frames) if frames else None,
                'frames': len(frames), 'physics': physics, 'errors': [], 'render_settings': render,
                'interaction': evidence['interaction'],
                'render_qa': {'assessed': bool(frames),
                    'passed': all(frame['quality']['passed'] for frame in frames) if frames else None,
                    'failed_views': [{'frame_id': frame['frame_id'], 'reasons': frame['quality']['reasons']}
                                     for frame in frames if not frame['quality']['passed']]},
                'capture_scope': scope, 'scene_format': 'usdc' if scope['scene_export_requested'] else None,
                'scene_resources': [],
                'native_receipts': str(attempt / 'jobs'), 'session_id': identity,
                'reused_frames': reused_frames}
            if render_plan is not None:
                report['view_render_plan'] = evidence['view_render_plan'] = render_plan
            write_json(incoming / 'evidence.json', evidence)
            if exposure:
                report['exposure_preflight'] = exposure
            write_json(incoming / 'report.json', report)
            write_json(incoming / 'program.json', program)
            save_checkpoint(incoming, checkpoint, frames, compiled, token, targets, rendered_sources,
                            exposure, entities, mesh_intersections)
            check_cancelled(stop, 'capture publication')
            # Release the CUDA world before publishing. On reload the same
            # retained close request and immutable capture files are reused.
            if not frozen_views:
                requests.extension('close', 'scene.close', {'session_id': identity, 'delete': False})
            prepare_acknowledgments(attempt, token, client.endpoint, downloaded_jobs)
            verify_admitted_program(directory, unit, program, mesh_versions(store.root, program))
            store.publish_capture(task['id'], token, incoming)
            acknowledge_published(attempt, destination, token, client)
            record_progress(directory, 'isaac_sim_captured', views=len(frames),
                            capture_directory=str(destination), session_id=identity)
        finally:
            if own_client:
                client.close()
