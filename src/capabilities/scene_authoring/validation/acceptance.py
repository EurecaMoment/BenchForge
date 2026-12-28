"""Fail-closed operator admission for realistic, physically plausible scene production.

Native measurements and visual opinions remain separate. Conservative bounds
flag potential contact for review. Critical unresolved contact blocks acceptance.
"""
import json
import hashlib
import math
import re
from storage.capture_arrays import capture_array_path
from pathlib import Path

from capabilities.capture.quality import captured_exposure
from capabilities.scene_authoring.geometry.relations import native_part_bounds
from capabilities.scene_authoring.geometry.relations import overlap_unresolved
from capabilities.scene_authoring.geometry.relations import transported_mesh_bounds
from capabilities.scene_authoring.validation.policy import physical_scene_objects, policy_for, structure
from capabilities.scene_authoring.contracts.mounting import attachment
from capabilities.scene_authoring.validation.preflight import inspect_program
from capabilities.scene_authoring.validation.acceptance_receipt import require_accepted, verify_capture_versions
from capabilities.scene_authoring.validation.evidence_versions import required_frame_files
from capabilities.scene_authoring.validation.diagnostics import ScenePreflightError, format_issue
from capabilities.scene_authoring.validation.review_reference import facing_observation_issue
from capabilities.scene_authoring.validation.support_relations import (
    native_support, relation_requires_measurement, support_check, support_path, visual_relation_indices,
)
from storage.files import safe_path
from capabilities.scene_authoring.validation import visual_fidelity


def native_capture(report, evidence, capture):
    """Recognize a unified capture only when its published frames match its native job manifest."""
    protocol = 'isaacsim_rpc.v1.SimulationService'
    if evidence.get('origin') == 'isaac_native':
        return True
    if (evidence.get('origin') != 'isaacsim_rpc' or report.get('protocol') != protocol
            or evidence.get('protocol') != protocol or not report.get('token')
            or report['token'] != evidence.get('token') or report.get('manifest') != 'manifest.json'):
        return False
    try:
        manifest = json.loads((capture / 'manifest.json').read_text(encoding='utf-8'))
        jobs = manifest['jobs']
        ids = [job['job_id'] for job in jobs]
        if (not ids or ids != report.get('job_ids') or ids != evidence.get('job_ids')
                or manifest['protocol'] != protocol or manifest['capture_token'] != report['token']
                or manifest['schema'] != 'benchforge.isaacsim_manifest/v1'):
            return False
        images = {(job['job_id'], item['relative_path'].removeprefix(job['job_id'] + '/')): item
                  for job in jobs for item in job['artifacts'] if item['name'] == 'render.png'}
        frames = evidence['frames']
        if not frames:
            return False
        for frame in frames:
            name = frame['frame_id']
            match = re.fullmatch(r'(?:view_(\d+)|process_view_(\d+)_step_(\d+))', name)
            if not match or frame['image'] != name + '.png':
                return False
            step = frame['step_id']
            if match[3] and int(match[3]) != step:
                return False
            source = f'frames/frame_{step:06d}/views/view_{match[1] or match[2]}/render.png'
            records = [images[job_id, source] for job_id in ids if (job_id, source) in images]
            if len(records) != 1:
                return False
            image = safe_path(capture, frame['image'], must_exist=True)
            if image.stat().st_size != records[0]['size_bytes']:
                return False
            with image.open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != records[0]['sha256']:
                    return False
    except (OSError, TypeError, KeyError, ValueError):
        return False
    return True

SCENE_ACCEPTANCE_POLICY_VERSION = 10
MISSING_TRELLIS_REVIEW = 'Visual review must assess principal TRELLIS asset substitutions on the saved views'

VISUAL_CHECKS = {'object_identity', 'realistic_scale', 'support_and_attachment',
                 'functional_layout', 'access_and_clearance', 'scene_completeness'}


# Read scene acceptance policies based on explicit execution mode or existing configuration.
def _policy_for_mode(root, execution_mode):
    return policy_for(root) if execution_mode is None else policy_for(root, execution_mode)


# Require reviews to reference real captured views with valid observation content, not substituting text length for evidence.
def captured_observation(row, frames):
    """A real view and useful text are required; verbosity is not evidence."""
    return (isinstance(row,dict) and isinstance(row.get('view'),str) and row['view'] in frames and
            isinstance(row.get('observation'),str) and bool(row['observation'].strip()))


def visual_issue(row, fallback):
    issue = row.get('issue') if isinstance(row, dict) else None
    return issue.strip() if isinstance(issue, str) and issue.strip() else fallback


def normalize_review_checks(review):
    """Accept equivalent check placement while retaining conflicting verdicts."""
    review = dict(review)
    alignment = review.get('brief_alignment')
    if not isinstance(alignment, dict):
        return review, []
    alignment = dict(alignment)
    issues = []
    for key in ('requirement_checks', 'relation_checks'):
        if key not in review:
            continue
        if key not in alignment:
            alignment[key] = review[key]
            continue
        left, right = alignment[key], review[key]
        if left == right:
            continue
        def indexed(rows):
            if not isinstance(rows, list) or any(
                    not isinstance(row, dict) or type(row.get('index')) is not int for row in rows):
                return None
            mapped = {row['index']: row for row in rows}
            return mapped if len(mapped) == len(rows) else None

        nested, top = indexed(left), indexed(right)
        if nested is None or top is None or nested != top:
            issues.append('Visual review has conflicting ' + key + ' placements')
    review['brief_alignment'] = alignment
    return review, issues


def scene_brief_check_targets(brief, native_checks):
    """Enumerate the saved contract indices used by reviewers and the acceptance gate."""
    from capabilities.scene_authoring.contracts.requirements import scene_requirements

    return {
        'requirement_checks': {row['index']: row for row in scene_requirements(brief)},
        'relation_checks': {i: {**brief['relations'][i], 'index': i}
                            for i in sorted(visual_relation_indices(brief, native_checks))},
    }


def normalize_review_views(review, frames):
    """Resolve equivalent captured-view names without guessing picture order."""
    names = {name for name in frames if isinstance(name, str)}
    aliases = {}
    for name in names:
        stem = Path(name).stem
        candidates = {name.casefold(), stem.casefold()}
        numbered = re.fullmatch(r'view_([0-9]+)', stem)
        if numbered:
            candidates.update({numbered[1], numbered[1] + '.png'})
        for alias in candidates:
            aliases.setdefault(alias, set()).add(name)

    def visit(value):
        if isinstance(value, list):
            return [visit(item) for item in value]
        if not isinstance(value, dict):
            return value
        result = {key: visit(item) for key, item in value.items()}
        view = result.get('view')
        if isinstance(view, str) and view not in names:
            alias = view.strip().casefold()
            matches = aliases.get(alias, set())
            if len(matches) == 1:
                result['view'] = next(iter(matches))
        return result

    return visit(review)


def task_fitness_issues(fitness, frames, *, has_brief):
    """Every task-level verdict needs evidence from this capture, including positive verdicts."""
    issues = []
    # A frozen brief already has an evidence-backed verdict for each S2 hard
    # requirement. A free-text summary cannot introduce a new protected one.
    criteria = ('answerability', 'ground_truth') if has_brief else ('user_requirements', 'answerability', 'ground_truth')
    for criterion in criteria:
        row = fitness.get(criterion) if isinstance(fitness, dict) else None
        if not captured_observation(row, frames) or type(row.get('passed')) is not bool:
            issues.append('Missing captured-view assessment: ' + criterion)
        elif not row['passed']:
            issues.append(visual_issue(row, row['observation']))
    return issues








# Pre-check scenes against enabled production policies, blocking programs failing admission criteria.
def admit_program(root, program, *, allow_generated=False, execution_mode=None,
                  reference_estimate=None, previous_program=None, prior_scene_directory=None,
                  enforce_reference_assets=False, review_brief=None, reviewed_mesh_bindings=None):
    policy = _policy_for_mode(root, execution_mode)
    if not policy:
        return {'enforced': False, 'passed': None, 'evaluation_status': 'not_evaluated'}
    bindings = reviewed_mesh_bindings or {}
    reviewed_meshes = {
        obj['id'] for obj in program['objects'] if obj.get('kind') == 'mesh'
        and obj.get('asset_id') and bindings.get(obj['id']) == obj['asset_id']
    } if bindings else frozenset()
    report = inspect_program(root, program, policy=policy, allow_generated=allow_generated,
                             reviewed_authored_meshes=reviewed_meshes,
                             reference_estimate=reference_estimate, previous_program=previous_program,
                             prior_scene_directory=prior_scene_directory,
                             enforce_reference_assets=enforce_reference_assets, review_brief=review_brief)
    if not report['passed']:
        raise ScenePreflightError(report)
    return report




def _capture_versions(capture, evidence, issues):
    """Collect accepted native dependencies and verify exported geometry."""
    files = [Path(capture).parent/'program.json',Path(capture)/'report.json',Path(capture)/'evidence.json']
    export = evidence.get('native_geometry_export')
    if export is not None:
        name = export.get('file') if isinstance(export, dict) else None
        job = export.get('job_id') if isinstance(export, dict) else None
        public_export = name == 'scene.usdc' and evidence.get('capture_scope', {}).get('scene_export_requested')
        if (evidence.get('mode') not in ('persistent_scene', 'shared_snapshot')
                or (name != 'native_geometry.usdc' and not public_export)
                or not isinstance(job, str) or not job or job not in evidence.get('job_ids', ())):
            issues.append('Native geometry export must belong to the settled capture job roster')
        else:
            file = Path(capture) / name
            if not file.is_file() or file.is_symlink():
                issues.append('Native geometry export is missing from the settled capture')
            else:
                files.append(file)
    for entity in evidence.get('entities', {}).values():
        geometry = entity.get('geometry_evidence') or {}
        if geometry.get('source') != 'native_flattened_usd':
            continue
        name = geometry.get('file')
        if not isinstance(name, str) or Path(name).name != name:
            issues.append('Native geometry receipt needs a capture-local export')
            continue
        file = Path(capture) / name
        if not file.is_file() or file.is_symlink():
            issues.append('Native geometry export is missing')
            continue
        with file.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != geometry.get('sha256'):
                issues.append('Native geometry export changed after measurement')
        files.append(file)
    try:
        for file in required_frame_files(capture, evidence.get('frames', [])):
            if not file.is_file() or file.is_symlink():
                issues.append('Required native frame evidence is missing: ' + file.name)
            else:
                files.append(file)
    except ValueError as error:
        issues.append(str(error))
    for frame in evidence.get('frames', []):
        if not isinstance(frame, dict) or not isinstance(frame.get('frame_id'), str):
            continue
        name = frame['frame_id']
        if not re.fullmatch(r'(?:view_[0-9]+|process_view_[0-9]+_step_[0-9]+)', name):
            continue
        files.append(Path(capture) / (name + '.json'))
        files.extend(capture_array_path(Path(capture) / (name + suffix))
                     for suffix in ('_depth.npy', '_semantic.npy', '_instance.npy',
                                    '_normal_world.npy', '_range.npy', '_valid.npy'))
    for action in evidence.get('interaction', {}).get('action_results', []):
        if not isinstance(action, dict):
            continue
        recording = action.get('recording') or {}
        for name in (action.get('trajectory_file'), action.get('before_image'), action.get('after_image'),
                     recording.get('timeline_file'), recording.get('video')):
            if isinstance(name, str) and Path(name).name == name:
                files.append(Path(capture) / name)
    return {file.relative_to(Path(capture).parent).as_posix():[file.stat().st_size,file.stat().st_mtime_ns] for file in dict.fromkeys(files) if file.is_file()}


# Synthesize real captures, physics, geometry, and per-view reviews to generate production scene acceptance conclusions.
def capture_acceptance(root, program, report, evidence, review, capture, execution_mode=None, *, source_receipt=None, prior_physical=None, review_amendment=None):
    """Require actual native capture, physics, geometry and per-view life review."""
    policy = _policy_for_mode(root, execution_mode)
    if execution_mode == 'exploration' or not policy:
        return {
            'enforced': False,
            'passed': None,
            'evaluation_status': 'not_evaluated',
            'execution_mode': execution_mode or 'exploration',
        }
    view_names = {row['frame_id'] + '.png' for row in evidence.get('frames', [])
                  if isinstance(row, dict) and isinstance(row.get('frame_id'), str)}
    view_names.update(action[key] for action in evidence.get('interaction', {}).get('action_results', [])
                      if isinstance(action, dict) for key in ('before_image', 'after_image')
                      if isinstance(action.get(key), str))
    review = normalize_review_views(review, view_names)
    review, schema_issues = normalize_review_checks(review)
    issues = list(schema_issues)
    schema_verdict_failed = False
    physical_advisories = []
    physical_diagnostics = []
    admission={}
    capture = Path(capture)
    if prior_physical is not None:
        if {'program.json', 'capture/report.json', 'capture/evidence.json'} <= prior_physical.get('evidence_versions', {}).keys():
            verify_capture_versions(capture.parent, prior_physical['evidence_versions'])
        else:
            prior_physical = None
    cached_mesh_bounds = {row['object_id']: row for row in (prior_physical or {}).get('mesh_bound_checks', [])}
    cached_mesh_versions = (prior_physical or {}).get('mesh_versions', {})
    prior_revision = re.fullmatch(r'revision_(\d+)', capture.parent.name)
    # The current admission binds source geometry prior to execution; its
    # exact program and mesh versions still have to agree before its reuse.
    admission_directory = capture.parent if prior_revision else None
    try:
        from capabilities.scene_authoring.validation.evidence_versions import reviewed_capture_meshes

        admission = admit_program(
            root, program, execution_mode=execution_mode, prior_scene_directory=admission_directory,
            review_brief=review_amendment['brief'] if review_amendment else None,
            reviewed_mesh_bindings=reviewed_capture_meshes(root, capture.parent, program),
        )
    except ScenePreflightError as error:
        admission = error.report
        issues.extend(format_issue(row) for row in admission['issues'] if row['blocking'])
        physical_diagnostics.extend(row for row in admission['issues'] if row['blocking'])
    except (ValueError, OSError, KeyError, TypeError) as error:issues.append(str(error))
    physics = evidence.get('physics', {})
    if report.get('status') != 'captured' or not native_capture(report, evidence, capture):
        issues.append('Actual native rendered capture is required')
    if report.get('renderable') is not True:
        failed = [frame for frame in evidence.get('frames', [])
                  if isinstance(frame, dict) and frame.get('quality', {}).get('passed') is False]
        if not failed:
            issues.append('Captured views did not pass native rendering quality checks')
        for frame in failed:
            quality = frame['quality']
            issues.append(f"{frame.get('frame_id')}: native rendering quality failed: {', '.join(quality.get('reasons', []))}")
            if quality.get('unverified_required_objects'):
                issues.append(f"{frame.get('frame_id')}: required objects lack valid native-supported pixels: "
                              + ', '.join(quality['unverified_required_objects']))
            for target in (quality.get('target_exposure') or {}).get('clipped_targets', []):
                issues.append(f"{frame.get('frame_id')}: {target['object_id']} {target['reason']}")
    for frame in evidence.get('frames', []):
        if not isinstance(frame, dict):
            continue
        try:
            measured = captured_exposure(frame, capture)
        except OSError as error:
            issues.append(f"{frame.get('frame_id')}: saved RGB could not be decoded ({error})")
            continue
        if measured and measured['reason']:
            issues.append(f"{frame['frame_id']}: saved RGB is {measured['reason']} "
                          f"({measured['pure_white_fraction']:.1%} pure white, {measured['overexposed_fraction']:.1%} near white, "
                          f"{measured['underexposed_fraction']:.1%} near black, RGB standard deviation {measured['rgb_std']:.2f})")
    if not report.get('token') or evidence.get('token') != report.get('token'):
        issues.append('Native capture evidence must bind this exact capture token')
    if (physics.get('stable') is not True or not isinstance(physics.get('steps'), int) or physics['steps'] < 60
            or not isinstance(physics.get('dt'), (int,float)) or not math.isfinite(physics['dt']) or physics['dt'] <= 0):
        issues.append('A stable native physics rollout of at least 60 steps is required')
    actions=[row for row in program.get('interactions',program.get('affordances',[])) if row.get('action')=='apply_force']
    if actions:
        interaction=evidence.get('interaction',{})
        results={row.get('id'):row for row in interaction.get('action_results',[]) if isinstance(row,dict)}
        for action in actions:
            result=results.get(action['id'],{})
            if (interaction.get('validated') is not True or result.get('success') is not True or
                    result.get('action')!='apply_force' or result.get('object_id')!=action['object_id'] or
                    any(not isinstance(result.get(key),str) or not (Path(capture)/result[key]).is_file()
                        for key in ('trajectory_file','before_image','after_image'))):
                issues.append(action['id']+': native interaction needs a passing trajectory and before/after evidence')
    brief = admission.get('scene_brief')
    required_physics = physical_scene_objects(program, brief)
    entities = evidence.get('entities', {})
    boxes = {}
    executed_parts = {}
    mesh_bound_checks=[];mesh_versions={}
    dependencies={row.get('entity_id'):row for row in evidence.get('asset_dependencies',[]) if isinstance(row,dict)}
    for obj in program['objects']:
        row = entities.get(obj['id'], {})
        box = row.get('world_aabb', {})
        lo, hi = box.get('min', []), box.get('max', [])
        if (len(lo) != 3 or len(hi) != 3 or not all(isinstance(v,(int,float)) and math.isfinite(v) for v in [*lo,*hi])
                or any(hi[i] <= lo[i] for i in range(3)) or (obj['id'] in required_physics
                and not (isinstance(row.get('collision'), dict) and row['collision'].get('paths')))):
            issues.append(obj['id'] + ': native bounds/collider receipt missing')
            physical_diagnostics.append({'code': 'native_bounds_or_collider_missing', 'object_ids': [obj['id']],
                                         'blocking': True, 'evidence': {'world_aabb': box, 'collision': row.get('collision')}})
            continue
        boxes[obj['id']] = (lo,hi)
        executed_parts[obj['id']] = native_part_bounds(row)
        if obj.get('kind')=='mesh' and obj.get('asset_id'):
            from capabilities.asset_generation.mesh_storage import mesh_path, read_mesh
            file=mesh_path(Path(root)/'generated_assets'/obj['asset_id'])
            try:
                stat = file.stat()
                version = [stat.st_size, stat.st_mtime_ns]
                cached = cached_mesh_bounds.get(obj['id'])
                if cached and cached_mesh_versions.get(str(file)) == version:
                    tight = cached['min'], cached['max']
                else:
                    mesh = read_mesh(file, vertices_only=True)
                    tight=transported_mesh_bounds(row,dependencies.get(obj['id'],{}),mesh)
                if tight and all(tight[0][i]>=lo[i]-.002 and tight[1][i]<=hi[i]+.002 for i in range(3)):
                    boxes[obj['id']]=tight
                    mesh_versions[str(file)]=version
                    mesh_bound_checks.append({'object_id':obj['id'],'min':tight[0],'max':tight[1],
                        'basis':'all transported source vertices under final native world transform; overlap exclusion only'})
            except (OSError,ValueError,TypeError,KeyError):pass
    by_id = {obj['id']: obj for obj in program['objects']}
    brief_relations = (brief or {}).get('relations', [])
    support_hops = {child for relation in brief_relations if relation['type'] == 'supported_by'
                    for child in support_path(by_id, relation['source'], relation['target'])[:-1]}
    mount_sources = {row['source'] for row in brief_relations if row['type'] == 'mounted_to'}
    from capabilities.scene_authoring.geometry.usd_measurements import (
        SUPPORT_SAMPLING_REVISION, measure_mount_surfaces, measure_support_surfaces,
    )
    refresh_support = {identity for identity in support_hops if identity in entities
                       and (entities[identity].get('support_measurement') or {}).get('sampling_revision')
                       != SUPPORT_SAMPLING_REVISION}
    mount_surfaces = {}
    support_surfaces = {}
    if mount_sources or refresh_support:
        geometry = next((capture / name for name in ('scene.usdc', 'native_geometry.usdc')
                         if (capture / name).is_file()), None)
        if geometry is not None:
            prior = prior_physical or {}
            mount_surfaces = (prior['native_mount_measurements'] if 'native_mount_measurements' in prior
                              else measure_mount_surfaces(geometry, entities, program))
            support_surfaces = (prior['native_support_measurements'] if 'native_support_measurements' in prior
                                else measure_support_surfaces(geometry, entities, program,
                                                              child_ids=refresh_support))
            entities = {identity: {**entity, **({'support_measurement': support_surfaces[identity]}
                        if identity in support_surfaces else {})} for identity, entity in entities.items()}
    verified_mounts = set()
    support_states = {}
    support_evidence = {}
    unresolved_relations = set()
    for obj in program['objects']:
        if obj['id'] not in boxes or (structure(obj) and obj['id'] not in support_hops | mount_sources):
            continue
        lo,hi = boxes[obj['id']]
        try:mount = attachment(obj, by_id)
        except ValueError as error:issues.append(str(error));mount = None
        if mount:
            target = boxes.get(mount['target'])
            axis = mount['axis']
            pair = (obj['id'], mount['target'])
            witness = mount_surfaces.get(obj['id'])
            native_contact = witness and witness['passed']
            touching = inside = False
            if target:
                face = lo if mount['object_face'] == 'min' else hi
                target_face = target[0] if mount['target_face'] == 'min' else target[1]
                touching = abs(face[axis] - target_face[axis]) <= .04
                inside = all(min(hi[i], target[1][i]) - max(lo[i], target[0][i]) > .005
                             for i in range(3) if i != axis)
            if native_contact or touching and inside:
                verified_mounts.add(pair)
            else:
                mount_measurement = {'mount': mount, 'object_bounds_m': boxes[obj['id']],
                                     'target_bounds_m': target, 'surface_measurement': witness}
                if target:
                    mount_measurement['separation_m'] = max(
                        max(lo[i], target[0][i]) - min(hi[i], target[1][i]) for i in range(3))
                physical_diagnostics.append({'code': 'native_mount_unverified', 'object_ids': list(pair),
                    'blocking': not target or mount_measurement.get('separation_m', 0) > .04,
                    'evidence': mount_measurement})
                if not target:
                    issues.append('/'.join(pair) + ': native mount target evidence is missing')
                elif mount_measurement['separation_m'] > .04:
                    issues.append('/'.join(pair) + ': a measured gap separates the mount from its declared target')
                else:
                    unresolved_relations.add(pair)
                    physical_advisories.append('/'.join(pair) + ': static mounting is unverified. Check actual attachment')
            if obj['id'] not in support_hops:
                continue
        support = obj['support']
        pair = (obj['id'], support)
        passed, detail = native_support(*pair, boxes, entities, executed_parts,
                                        declared_parent=by_id.get(support))
        if passed is False or (support != 'ground' and support not in boxes):
            issues.append('/'.join(pair) + ': ' + detail)
        elif passed is None:
            physical_advisories.append('/'.join(pair) + ': ' + detail)
        support_states[pair] = passed
        measurement = entities[obj['id']].get('support_measurement') or {}
        details = {key: measurement[key] for key in (
            'source', 'file', 'sample_count', 'candidate_triangle_count', 'contact_patch_area_m2',
            'contact_tolerance_m', 'touch_tolerance_m', 'passed') if key in measurement}
        gaps = [row['vertical_gap_m'] for row in measurement.get('near_contact_samples', [])]
        if gaps:
            details.update(min_vertical_gap_m=min(gaps), max_vertical_gap_m=max(gaps))
        details.update(object_bounds_m=boxes[obj['id']], support_bounds_m=boxes.get(support), finding=detail)
        support_evidence[pair] = details
        if passed is not True:
            physical_diagnostics.append({'code': 'native_support_unverified', 'object_ids': list(pair),
                                         'blocking': passed is False or (support != 'ground' and support not in boxes),
                                         'evidence': details})
    for i, left in enumerate(program['objects']):
        for right in program['objects'][i+1:]:
            if left['id'] not in boxes or right['id'] not in boxes:continue
            if structure(left) and structure(right):continue
            pair = (left['id'], right['id'])
            if pair in verified_mounts or pair[::-1] in verified_mounts:continue
            left_parts = executed_parts.get(left['id']) or [boxes[left['id']]]
            right_parts = executed_parts.get(right['id']) or [boxes[right['id']]]
            if overlap_unresolved(left_parts, right_parts):
                a, b = boxes[pair[0]]
                c, d = boxes[pair[1]]
                physical_diagnostics.append({'code': 'native_bounds_overlap', 'object_ids': list(pair),
                    'blocking': False, 'basis': 'native_world_aabb',
                    'evidence': {'overlap_extent_m': [min(b[k], d[k]) - max(a[k], c[k]) for k in range(3)]}})
                label = left['id'] + '/' + right['id']
                physical_advisories.append(label + ': conservative bounds overlap. Check actual contact, clearance or obstruction where the task depends on it')
    style=admission.get('scene_style','realistic_assets')
    native_relation_checks = []
    action_objects = {row.get('object_id') for row in actions}
    for index, relation in enumerate(brief_relations):
        kind = relation['type']
        if kind not in {'supported_by', 'mounted_to'}:
            continue
        source, target = relation['source'], relation['target']
        if kind == 'supported_by':
            passed, hops = support_check(by_id, source, target, support_states)
            for hop in hops:
                hop['measurement'] = support_evidence.get((hop['source'], hop['target']), {})
        else:
            pair = (source, target)
            passed = None if pair in unresolved_relations else pair in verified_mounts
            hops = []
        affected = {source, target} | {obj for hop in hops for obj in (hop['source'], hop['target'])}
        needs_native = relation_requires_measurement(relation) or any(
            obj in action_objects or by_id.get(obj, {}).get('dynamic') is True for obj in affected)
        staging = relation.get('purpose') == 'staging' and not needs_native
        if staging and passed is not True:
            if kind == 'supported_by':
                actual = by_id.get(source, {}).get('support')
                passed, hops = support_check(by_id, source, actual, support_states) if actual else (None, [])
                for hop in hops:
                    hop['measurement'] = support_evidence.get((hop['source'], hop['target']), {})
            else:
                actual = next((parent for child, parent in verified_mounts if child == source), None)
                passed = True if actual else None
        else:
            actual = target
        visual_required = passed is None and not needs_native and not staging
        if passed is False or (passed is None and (needs_native or staging)):
            declared = by_id.get(source, {}).get('support') if kind == 'supported_by' else actual
            issues.append(f'Scene brief {kind} relation lacks required native evidence: {source} -> {target}. '
                          f'Declared support or mount: {declared!r}. Measured hops: '
                          + ', '.join(f"{hop['source']} -> {hop['target']} ({hop['passed']})" for hop in hops))
        native_relation_checks.append({
            'index': index, 'type': kind, 'source': source, 'target': target, 'passed': passed,
            **({'purpose': 'staging', 'verified_target': actual if passed is True else None}
               if staging else {}),
            'evidence': 'capture/evidence.json', 'support_hops': hops,
            **({'advisory': True, 'visual_check_required': True} if visual_required else {}),
            'basis': 'native world bounds, support surfaces and directed static mounts',
        })
    for row in evidence.get('native_mesh_intersections', []):
        if row.get('status') == 'crossing':
            pair = row['object_ids']
            physical_advisories.append('/'.join(pair) + ': measured native collision triangles cross; '
                                       'inspect whether this intersection is intentional or affects the task')
            physical_diagnostics.append({'code': 'native_collision_triangle_crossing', 'object_ids': pair,
                                         'blocking': False, 'basis': row.get('basis'), 'evidence': row})
    for item in physical_diagnostics:
        object_ids = set(item.get('object_ids', []))
        item['affected_relations'] = [
            index for index, relation in enumerate(brief_relations)
            if object_ids & set(support_path(by_id, relation['source'], relation['target'])
                                if relation['type'] == 'supported_by' else [relation['source'], relation['target']])]
    check_targets = scene_brief_check_targets(brief, native_relation_checks) if brief else {}
    physical_issues=list(issues)
    source_issue = source_receipt and source_receipt['status'] not in {'verified', 'not_applicable'}
    if source_issue:
        issues.append('Scene source verification failed: ' + source_receipt['reason'])
    frames = {row.get('frame_id') + '.png' for row in evidence.get('frames', []) if isinstance(row.get('frame_id'), str)}
    frames = {name for name in frames if (Path(capture)/name).is_file()}
    visual_review_views = set()
    for result in evidence.get('interaction',{}).get('action_results',[]):
        if not isinstance(result,dict):continue
        for key in ('before_image','after_image'):
            name=result.get(key)
            if isinstance(name, str) and Path(name).name == name and (capture/name).is_file():
                frames.add(name)
                visual_review_views.add(name)
    expected = {'view_' + str(i) + '.png' for i in range(len(program.get('cameras', [])))}
    visual_review_views.update(expected)
    visual_review_views.update(
        row['frame_id'] + '.png' for row in visual_fidelity.review_frames(evidence.get('frames', []))
        if isinstance(row.get('frame_id'), str) and row['frame_id'] + '.png' in frames)
    if not expected or not expected <= frames:
        issues.append('Every planned camera must have an actual captured view for production acceptance')
    fidelity_required = visual_fidelity.active(program, capture.parent)
    boundary_evidence = []
    if fidelity_required:
        issues.extend(visual_fidelity.bound_material_issues(root, program, evidence))
        boundary_evidence = (prior_physical['environment_coverage'] if prior_physical is not None
                             and 'environment_coverage' in prior_physical else
                             visual_fidelity.captured_coverage(program, evidence.get('frames', []), capture))
        for row in boundary_evidence:
            if row['passed']:
                continue
            if visual_fidelity.coverage_requires_review(row):
                visual_review_views.add(row['view'])
            else:
                detail = row.get('error') or f"{row['uncovered_fraction']:.2%} of view rays expose unbound environment"
                issues.append(f"{row['view']}: {detail}")
        checked_views = {row['view'] for row in boundary_evidence}
        missing_views = expected - checked_views
        if missing_views:
            issues.append('Formal environment acceptance requires captured native depth for: '
                          + ', '.join(sorted(missing_views)))
    visual_pending = bool(physical_issues) and review.get('visual_review_skipped') is True
    task_review = 'task_fitness' in review
    checks = review.get('life_review', {}).get('checks', [])
    if visual_pending:
        issues.append('Visual review not assessed: repair the physical precheck and capture again')
    for name in ([] if visual_pending else sorted(VISUAL_CHECKS)):
        rows = [row for row in checks if isinstance(row,dict) and row.get('check') == name]
        if len(rows) != 1 or rows[0].get('passed') is not True:
            issues.append(visual_issue(rows[0] if len(rows) == 1 else None, 'Visual/life check failed or missing: ' + name));continue
        observations = rows[0].get('evidence', [])
        if (not observations or any(not captured_observation(item, frames) for item in observations)
                or (name == 'scene_completeness' and not expected <= {item['view'] for item in observations})):
            issues.append('Life check lacks a concrete captured-view observation: ' + name)
    frozen_file = Path(capture).parent / 'scene_admission.json'
    if brief and frozen_file.is_file() and not review_amendment:
        frozen = json.loads(frozen_file.read_text(encoding='utf-8')).get('scene_brief')
        if not frozen or frozen.get('plan_version') != brief.get('plan_version'):
            issues.append('Scene brief changed during production; start a new capture for the revised brief')
    if brief and not visual_pending:
        alignment = review.get('brief_alignment', {})
        observed = alignment.get('observations', [])
        if not observed or any(not captured_observation(row,frames) for row in observed):
            issues.append('Scene brief alignment needs actual per-view observations')
        if not expected <= {row['view'] for row in observed if captured_observation(row,frames)}:
            issues.append('Scene brief alignment must account for every captured camera view')
        for key, targets in check_targets.items():
            expected_indices = set(targets)
            checks = alignment.get(key, [])
            # Native support and attachment findings are recorded separately.
            # A brief requirement for actual contact still needs positive evidence here.
            relevant=[row for row in checks if isinstance(row,dict) and type(row.get('index')) is int and
                      row['index'] in expected_indices] if isinstance(checks,list) else []
            # A checked incidental layout detail can be advisory. Hard requirements
            # and declared clearance must have positive task evidence.
            def advisory_relation(row):
                return (key == 'relation_checks' and row.get('advisory') is True
                        and brief['relations'][row['index']]['type'] not in {'clearance', 'supported_by', 'mounted_to'}
                        and not brief['relations'][row['index']].get('expected_direction'))

            if (not isinstance(checks, list) or len(relevant) != len(expected_indices) or
                    {row.get('index') for row in relevant} != expected_indices or
                    any(not captured_observation(row, frames) for row in relevant)):
                issue = 'Scene brief needs complete captured evidence for ' + key
                issues.append(issue)
                schema_issues.append(issue)
            for row in relevant:
                if row.get('passed') is not True and not advisory_relation(row):
                    schema_verdict_failed = True
                    fallback = (f"Scene brief {key}[{row['index']}] failed: {row.get('observation', '')}" if task_review
                                else 'Scene brief needs complete captured evidence for ' + key)
                    issues.append(visual_issue(row, fallback))
            if key == 'relation_checks':
                for row in relevant:
                    relation = brief['relations'][row['index']]
                    if relation['type'] in {'supported_by', 'mounted_to'} and row.get('view') not in expected:
                        issues.append(f"Scene brief relation {row['index']} needs a current planned camera view")
                    if relation['type'] == 'facing' and not advisory_relation(row):
                        issue = facing_observation_issue(relation, row, evidence.get('frames', []))
                        if issue:
                            issues.append(issue)
    expected_status='matches_declared_geometry' if style=='simplified_geometry' else 'visually_plausible'
    if not visual_pending:
        if fidelity_required:
            issues.extend(visual_fidelity.review_issues(
                review, frames, set(by_id), required_views=visual_review_views))
        usage = review.get('reference_mesh_usage')
        if style != 'simplified_geometry' and usage and usage.get('other_geometry'):
            substitutions = review.get('trellis_substitutions')
            if not isinstance(substitutions, list):
                issues.append(MISSING_TRELLIS_REVIEW)
            else:
                for row in substitutions:
                    if (not isinstance(row, dict) or row.get('object_id') not in usage['other_geometry']
                            or not captured_observation({'view': row.get('view'), 'observation': row.get('issue')}, frames)):
                        issues.append('TRELLIS substitution review needs a placed object, captured view and reason')
                        continue
                    issues.append(f"Restore a suitable TRELLIS mesh for {row['object_id']} ({row['view']}): {row['issue']}")
        if task_review:
            issues.extend(task_fitness_issues(review['task_fitness'], frames, has_brief=bool(brief)))
        else:
            # Older reviewers report the same visual judgment in several summaries.
            alignment = review.get('brief_alignment', {})
            if (review.get('acceptable') is not True or review.get('visual_realism', {}).get('status') != expected_status
                    or (brief and (alignment.get('passed') is not True or alignment.get('hard_requirements_preserved') is not True
                                   or alignment.get('unresolved') != []))):
                details = review.get('issues')
                issues.extend(details if isinstance(details, list) and details and all(isinstance(x, str) and x.strip() for x in details)
                              else ['Captured views did not establish task and scene brief acceptance'])
    versions = _capture_versions(capture, evidence, issues)
    issues = list(dict.fromkeys(issues))
    suggestions = list(review.get('optional_suggestions') or [])
    if task_review and not issues:
        # Keep nonblocking observations when a reviewer's prose disagrees with its evidence checks.
        alignment = review.get('brief_alignment') or {}
        suggestions.extend(review.get('issues') or [])
        suggestions.extend(alignment.get('unresolved') or [])
        unindexed = review['task_fitness'].get('user_requirements') if brief else None
        if isinstance(unindexed, dict) and unindexed.get('passed') is False:
            suggestions.append(visual_issue(unindexed, unindexed.get('observation')))
    layout_identity = {}
    artifact_integrity = {}
    if not issues:
        from capabilities.scene_authoring.contracts.layout_identity import committed_layout_identity
        layout_identity = committed_layout_identity(root, capture.parent, program, evidence, brief, source_receipt)
        from capabilities.scene_authoring.validation.evidence_versions import freeze_artifact_integrity
        artifact_integrity = freeze_artifact_integrity(capture.parent, versions)
    return {'schema':'benchforge.scene-acceptance/v1','policy_version':SCENE_ACCEPTANCE_POLICY_VERSION,
            **({'layout_identity': layout_identity} if layout_identity else {}),
            'enforced':True,'passed':not issues,'issues':issues,
            'review_schema_issues':list(dict.fromkeys(schema_issues)),
            'review_schema_retryable':bool(schema_issues) and not schema_verdict_failed
                                     and set(issues) <= set(schema_issues),
            **({'artifact_integrity': artifact_integrity} if artifact_integrity else {}),
            **({'scene_source_receipt': source_receipt} if source_receipt and source_receipt['status'] != 'not_applicable' else {}),
            'optional_suggestions':list(dict.fromkeys(s for s in suggestions if isinstance(s, str) and s.strip())),
            'physical_issues':physical_issues,'physical_advisories':physical_advisories,'visual_status':'not_assessed' if visual_pending else 'assessed',
            'native_relation_checks':native_relation_checks,
            'native_support_measurements': support_surfaces, 'native_mount_measurements': mount_surfaces,
            **({'environment_coverage': boundary_evidence,
                'visual_fidelity': review.get('visual_fidelity')} if fidelity_required else {}),
            'physical_diagnostics':physical_diagnostics,
            'mesh_bound_checks':mesh_bound_checks,'mesh_versions':mesh_versions,
            'scene_id':program.get('scene_id'),'capture_token':report.get('token'),'evidence_versions':versions,
            'scene_style':style,'geometry_exception':admission.get('geometry_exception'),'scene_brief':brief,
            **({'review_amendment': review_amendment} if review_amendment else {}),
            'physical_scope':'native settling and collider receipts; conservative contact, support and clearance leads are evaluated using capture evidence',
            'life_scope':'per-view model visual judgment, not measured truth or human certification',
            'on_failure': ('inspect the frozen selection and capture lineage before any scene resubmission; keep the captured images'
                           if source_issue else
                           'retain all failed evidence; gather independent physical and visual issues, batch-preflight a complete repair candidate, then recapture within budget; never export or mark complete')}
