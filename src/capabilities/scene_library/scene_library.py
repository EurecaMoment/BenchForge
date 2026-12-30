"""Workspace scene catalog and versioned per-conversation source selections."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
from storage.json_io import write_json as publish_json
import re
import time

from service_access.scene_service import load_workbench_config
from service_access.scene_service import service_read
from capabilities.scene_library.observations import REFERENCE_IMAGE, diffusion_reference, stage_artifacts
from capabilities.scene_library.source_policy import load_policy
from capabilities.scene_library.source_policy import check_source
from capabilities.scene_library.source_policy import classify_planned
from capabilities.scene_library.source_policy import CLASSIFIER_VERSION
from capabilities.scene_library.source_policy import scene_design_parser
from capabilities.scene_library.acceptance import AuxiliarySceneError, verified_scene
from capabilities.scene_library.inventory import catalog_identity, label_variants, present_scene

SCHEMA = 'benchforge.scene-library/v1'
SELECTION_SCHEMA = 'benchforge.scene-selection/v1'


class LibraryError(ValueError):
    # Construct scene library errors and save status codes for caller-side conversion.
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# Require a registered absolute workspace, create its scene library, and reject linked directories.
def library_folder(workspace):
    workspace = Path(workspace)
    if not workspace.is_absolute() or not workspace.is_dir():
        raise LibraryError('A registered workspace is required', 403)
    folder = workspace / 'scene-library'
    if folder.is_symlink():
        raise LibraryError('The scene library must stay inside the workspace', 403)
    folder.mkdir(exist_ok=True)
    return folder


# Validate session identifiers and locate the scene selection file for the session, rejecting linked directories.
def selection_file(folder, session):
    if not re.fullmatch(r'session-[a-zA-Z0-9-]+', session):
        raise LibraryError('A conversation is required', 403)
    directory = folder / 'selections'
    if directory.is_symlink():
        raise LibraryError('Invalid selection directory', 403)
    directory.mkdir(exist_ok=True)
    return directory / (session + '.json')


# Read scene library JSON or return defaults, rejecting symlinked files.
def read_json(path, fallback):
    if path.is_symlink():
        raise LibraryError('Invalid library file', 403)
    return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else fallback


# The scene library retains target link checks; serialization and atomic publishing use a unified storage implementation.
def write_json(path, value):
    if path.is_symlink():
        raise LibraryError('Invalid library file', 403)
    publish_json(path, value)


# Use a file lock with timeout and expiration recovery to protect interface selection writes.
@contextmanager
def locked(folder):
    path = folder / '.write.lock'
    deadline = time.monotonic() + 5
    while True:
        try:
            with path.open('x') as handle:
                handle.write(str(time.time()))
            break
        except FileExistsError:
            try:
                if path.is_file() and not path.is_symlink() and time.time() - path.stat().st_mtime > 60:
                    path.unlink(missing_ok=True)
                    continue
            except FileNotFoundError:
                continue
            if time.monotonic() >= deadline:
                raise LibraryError('Scene library is busy; retry the change', 409)
            time.sleep(0.025)
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


# Paginated read of shared scene task metadata for subsequent verification of frozen evidence.
def completed_tasks(config):
    """Read shared scene metadata in pages before checking the saved evidence."""
    rows = []
    value = {}
    while True:
        page = service_read(config, '/workbench/scene-catalog', value)
        if page is None:
            raise ValueError('The service does not provide the shared scene catalog')
        rows.extend(page['items'])
        cursor = page['next']
        if cursor is None:
            return rows
        if cursor == value.get('after'):
            raise ValueError('The scene catalog cursor did not advance')
        value = {'after': cursor}


# Share OS directory locks for finalizers to protect final scene directory commits.
@contextmanager
def catalog_locked(folder):
    """Share the finalizer's OS lock; .write.lock only protects UI selections."""
    path = folder / 'catalog.json.lock'
    if path.is_symlink():
        raise LibraryError('Invalid library lock', 403)
    with path.open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt
            if handle.tell() == 0:
                handle.write(b'\0')
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == 'nt':
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


# Verify consistency of task, revision, and specification source directories, returning trusted native identities.
def native_identity(row, source_root):
    task = row.get('task_id')
    revision = row.get('revision')
    if not isinstance(task, str) or not re.fullmatch(r'sf_[a-zA-Z0-9_-]+\.scene\d+', task):
        return None
    if type(revision) is not int or revision < 0 or row.get('id') != task:
        return None
    try:
        source = Path(row['source_directory'])
        if not source.is_absolute() or source.is_symlink():
            return None
        canonical = source.resolve()
        canonical.relative_to(source_root)
        if canonical != (source_root / task / ('revision_' + str(revision))).resolve():
            return None
        return task, revision, str(canonical)
    except (OSError, ValueError, KeyError, TypeError):
        return None


# Preserve registry metadata written by finalizers, recalculating eligibility and admission results.
def registration_metadata(previous, fresh, folder, source_root):
    """Retain finalizer metadata, never its cached eligibility or admission."""
    identity = native_identity(fresh, source_root)
    if not identity or native_identity(previous, source_root) != identity:
        return {}
    if previous.get('source_role') != 'accepted_native_revision':
        return {}
    try:
        path = Path(previous['native_contract_path'])
        if not path.is_absolute() or path.is_symlink():
            return {}
        path.resolve().relative_to(folder.parent.resolve())
        if not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
            return {}
        receipt = read_json(path, {})
        contract = receipt.get('native_contract', {})
        if (receipt.get('source_task_id') != identity[0] or receipt.get('revision') != identity[1] or
            str(Path(receipt['runtime_revision']).resolve()) != identity[2] or
            str(Path(contract['source_directory']).resolve()) != identity[2] or
            receipt.get('capture_origin') != 'isaac_native' or
            receipt.get('acceptance_passed') is not True or receipt.get('acceptance_enforced') is not True or
            receipt.get('scene_design_id') != previous.get('scene_design_id') or
            receipt.get('scene_id') != previous.get('logical_scene_id') or
            not isinstance(previous.get('applied_plan'), dict) or
            receipt.get('applied_plan') != previous['applied_plan']):
            return {}
        fields = ('origin_session', 'scene_family', 'logical_scene_id', 'scene_design_id', 'split',
                  'applied_plan', 'source_role', 'native_contract_path', 'captured_view_count',
                  'program_path', 'scene_brief_provenance', 'source_history')
        saved = {key: previous[key] for key in fields if key in previous}
        acceptance = Path(identity[2]) / 'scene_acceptance.json'
        stat = acceptance.stat()
        version = {'path': str(acceptance.resolve()), 'bytes': stat.st_size, 'mtime_ns': stat.st_mtime_ns}
        if fresh.get('production_eligible') is True and contract.get('acceptance') == version:
            if isinstance(receipt.get('name'), str):
                saved['name'] = receipt['name']
            if isinstance(receipt.get('summary'), str):
                saved['description'] = receipt['summary']
        return saved
    except (OSError, ValueError, KeyError, TypeError):
        return {}


# Scan completed tasks, review exclusion policies, acceptance, and repair relationships, and construct current scene entries.
def scanned_items(config, folder, previous, tasks=None):
    source_root = Path(config['artifacts']).resolve()
    policy = load_policy(folder.parent, resolved=config)
    prior = {row['id']: row for row in previous['items']}
    repaired = read_json(folder / 'repairs.json', {})
    repaired_from = {value['task_id']: key for key, value in repaired.items()}
    items = []
    for task in completed_tasks(config) if tasks is None else tasks:
        if task['id'] in repaired:continue
        if not re.fullmatch(r'sf_[a-zA-Z0-9_-]+\.scene\d+', task['id']):
            continue
        unit = json.loads(task['unit']) if isinstance(task['unit'], str) else task['unit']
        try:
            check_source(policy, task_id=task['id'], run_id=task['run_id'])
        except ValueError:
            continue
        revision = unit['revision']
        source = source_root / task['id'] / ('revision_' + str(revision))
        if source.is_symlink() or not source.resolve().is_relative_to(source_root):
            continue
        intent = unit.get('intent', {})
        admission = None
        if policy.get('enabled'):
            program = source / 'program.json'
            if not program.is_file():
                program = source / 'capture/program.json'
            if not program.is_file():
                continue
            stat = program.stat()
            version = [stat.st_size, stat.st_mtime_ns]
            prior_item = prior.get(task['id'], {})
            identity = {'id': task['id'], 'task_id': task['id'], 'revision': revision,
                        'source_directory': str(source)}
            current_identity = native_identity(identity, source_root)
            cached = (prior_item.get('scene_admission', {})
                      if current_identity and native_identity(prior_item, source_root) == current_identity else {})
            declaration = cached.get('geometry_exception')
            plan_current = not declaration or scene_design_parser().plan_declaration_current(declaration)
            try:
                admission = cached if cached.get('program_version') == version and cached.get('classifier_version') == CLASSIFIER_VERSION and plan_current else {**classify_planned(read_json(program, {}), policy), 'program_version': version}
            except (ValueError, OSError, KeyError, TypeError):
                continue
            if not admission['allowed']:
                continue
        receipt = ((task.get('result') or {}).get('scene_review') or {}).get('production_acceptance') or {}
        try:
            verified = verified_scene(source_root, {**task, 'unit': unit})
            accepted = True
        except AuxiliarySceneError:
            continue
        except (ValueError, KeyError, OSError, TypeError):
            accepted = False
        if (policy.get('require_scene_brief') or policy.get('enforce_realism')) and not receipt.get('scene_brief'):accepted=False
        brief = receipt.get('scene_brief') or {}
        items.append({'id': task['id'], 'task_id': task['id'], 'run_id': task['run_id'], 'revision': revision,
                      'name': brief.get('name') or intent.get('name') or task['id'],
                      'description': (brief.get('summary') or intent.get('description') or '')[:1200],
                      'split': intent.get('split'), 'scene_family': intent.get('scene_family'),
                      'origin_session': task.get('origin_session'), 'created_at': task['created_at'],
                      'source_directory': str(source), 'available': (source / 'capture').is_dir(),
                      'scene_style': (admission or {}).get('scene_style', 'realistic_assets'),
                      'geometry_purpose': ((admission or {}).get('geometry_exception') or {}).get('purpose'),
                      'production_eligible': accepted})
        if accepted:
            items[-1]['inventory'] = verified['inventory']
        present_scene(items[-1])
        if task['id'] in repaired_from:
            items[-1]['repaired_from'] = repaired_from[task['id']]
        if admission is not None:
            items[-1]['scene_admission'] = admission
    return items


def distinct_scene_rows(items, duplicates, *, candidates=None, preferred=()):
    """Choose one available representative per registered group for this view."""
    def reference(row):
        return row['id'], row['revision']

    by_reference = {reference(row): row for row in items}
    representatives = {}

    def group(row):
        ref = reference(row)
        alias = duplicates.get(ref[0])
        if isinstance(alias, dict) and alias.get('revision') == ref[1]:
            keep_id, keep_revision = alias.get('keep'), alias.get('keep_revision')
            if isinstance(keep_id, str) and type(keep_revision) is int:
                keep = keep_id, keep_revision
                target = by_reference.get(keep)
                if target is None or target.get('split') == row.get('split'):
                    ref = keep
        target = by_reference.get(ref)
        return (catalog_identity(target) if target else ref), row.get('split')

    def rank(row):
        alias = duplicates.get(row['id'])
        registered_alias = isinstance(alias, dict) and alias.get('revision') == row['revision']
        created = str(row.get('created_at') or '')
        timestamp = (1, float(created)) if re.fullmatch(r'\d+(\.\d+)?', created) else (0, created)
        return (row.get('available') is True and row.get('production_eligible') is True,
                row.get('available') is True, reference(row) in preferred, not registered_alias,
                (row.get('inventory') or {}).get('native_geometry') is True,
                (row.get('inventory') or {}).get('views', 0),
                timestamp, row['revision'], row['id'])

    for row in items if candidates is None else candidates:
        key = group(row)
        old = representatives.get(key)
        if old is None or rank(row) > rank(old):
            representatives[key] = row
    chosen = {reference(row) for row in representatives.values()}
    return [row for row in items if reference(row) in chosen]


def distinct_selection(items, selected, duplicates):
    """Consolidate only references already present in this selection."""
    refs = {(r['id'], r['revision']) for r in selected}
    candidates = [r for r in items if (r['id'], r['revision']) in refs]
    representatives = distinct_scene_rows(items, duplicates, candidates=candidates)
    redundant = {(r['id'], r['revision']) for r in candidates} - {
        (r['id'], r['revision']) for r in representatives}
    return [r for r in selected if (r['id'], r['revision']) not in redundant]


def sync_catalog(config, folder, *, project_catalog=None):
    path = folder / 'catalog.json'
    previous = read_json(path, {'schema': SCHEMA, 'items': []})
    if previous.get('schema') != SCHEMA:
        raise LibraryError('This scene catalog uses an unsupported format', 409)
    items = scanned_items(config, folder, previous)
    source_root = Path(config['artifacts']).resolve()
    before = {row['id']: row for row in previous['items']}
    with catalog_locked(folder):
        # A finalizer can commit while the metadata query/native scan is running.
        latest = read_json(path, {'schema': SCHEMA, 'items': []})
        if latest.get('schema') != SCHEMA:
            raise LibraryError('This scene catalog uses an unsupported format', 409)
        registered = {row['id']: row for row in latest['items']}
        fresh = {row['id']: row for row in items}
        for task_id, row in registered.items():
            if (task_id in fresh and native_identity(row, source_root) == native_identity(fresh[task_id], source_root)):
                continue
            earlier = before.get(task_id, {})
            changed = (native_identity(row, source_root) != native_identity(earlier, source_root) or
                       row.get('native_contract_path') != earlier.get('native_contract_path') or
                       row.get('applied_plan') != earlier.get('applied_plan'))
            if not changed or not registration_metadata(row, row, folder, source_root):
                continue
            # Recheck only a newly committed native source missed by the query.
            # Ownership comes from its verified registration, never program provenance.
            task = {'id': row['task_id'], 'run_id': row['run_id'], 'unit': {'revision': row['revision']},
                    'created_at': row.get('created_at')}
            current = scanned_items(config, folder, latest, tasks=[task])
            if current:
                fresh[task_id] = current[0]
            else:
                fresh.pop(task_id, None)
        policy = load_policy(folder.parent, resolved=config)
        items = []
        for row in fresh.values():
            try:
                check_source(policy, task_id=row['task_id'], run_id=row['run_id'])
            except ValueError:
                continue
            row.update(registration_metadata(registered.get(row['id'], {}), row, folder, source_root))
            present_scene(row)
            items.append(row)
        label_variants(items)
        catalog = {**latest, 'schema': SCHEMA, 'items': items,
                   'scope': 'shared captured scenes from this operator service; original files retained'}
        if project_catalog is not None:
            project_catalog(catalog, folder)
        if catalog != latest:
            catalog['updated_at'] = time.time()
            write_json(path, catalog)
        return catalog


# List a limited number of public capture frames and valid cached videos, returning scene media availability.
def public_media(config, row):
    source = Path(row['source_directory'])
    capture = source / 'capture'
    frames = []
    if capture.is_dir() and not capture.is_symlink():
        for frame in sorted(capture.glob('view_*.png'), key=lambda path: path.name):
            if len(frames) >= 40:
                break
            if re.fullmatch(r'view_\d+\.png', frame.name) and frame.is_file() and not frame.is_symlink():
                frames.append({'file': 'capture/' + frame.name, 'bytes': frame.stat().st_size,
                               'kind': 'image', 'task_id': row['task_id'], 'revision': row['revision'], 'scene_name': row['name']})
    from capabilities.scene_library.preview_manifest import cached_preview
    saved = cached_preview(config, row['task_id'], row['revision'])
    video = {key: saved[key] for key in ('file', 'bytes', 'purpose', 'frame_count', 'source_path')} if saved else None
    if video:
        video.update(kind='video', task_id=row['task_id'], revision=row['revision'], scene_name=row['name'])
    programs = [source / 'program.json', source / 'capture/program.json']
    program = next((str(path) for path in programs if path.is_file() and not path.is_symlink()), None)
    description = row['description']
    tags = (row.get('inventory') or {}).get('tags', [])
    if tags:
        description = description.rstrip() + '\n\n' + ' · '.join(tag.replace('_', ' ').replace('.', ' / ') for tag in tags)
    return {**row, 'description': description, 'available': bool(frames or video), 'frames': frames, 'video': video,
            'diffusion_reference': diffusion_reference(config, row['task_id'], row['revision']),
            'frame_count': len(frames), 'program_path': program}


# Verify that the selected scenario revision remains valid and possesses production eligibility and media, returning precise source references.
def selected_sources(config, catalog, selected):
    by_id = {row['id']: row for row in catalog['items']}
    result = []
    for reference in selected:
        row = by_id.get(reference['id'])
        if not row or row['revision'] != reference['revision']:
            raise LibraryError('A selected scene changed or is unavailable; select its current version again', 409)
        if row.get('production_eligible') is False:
            raise LibraryError('The scenario has not passed physical and common-sense plausibility validation; re-collect and validate before use.',409)
        media = public_media(config, row)
        if not media['available']:
            raise LibraryError('A selected scene has no available captured media', 409)
        result.append({key: media[key] for key in ('id', 'run_id', 'task_id', 'revision', 'name', 'split',
                                                  'source_directory', 'program_path')})
    return result


# Read or initialize session selections, excluding scenarios that are excluded or have lost production eligibility.
def load_selection(config, folder, session, catalog, *, persist=True):
    path = selection_file(folder, session)
    saved = read_json(path, None)
    if saved is not None and (saved.get('schema') != SELECTION_SCHEMA or saved.get('session_id') != session):
        raise LibraryError('Invalid saved scene selection', 409)
    if saved is None:
        candidates = [row for row in catalog['items'] if row['origin_session'] == session
                      and row['available'] and row.get('production_eligible') is not False]
        duplicates = read_json(folder / 'duplicate-scenes.json', {})
        selected = [{'id': row['id'], 'revision': row['revision']}
                    for row in distinct_scene_rows(catalog['items'], duplicates, candidates=candidates)]
        saved = {'schema': SELECTION_SCHEMA, 'session_id': session, 'version': 1, 'selected': selected,
                 'allow_new_scenes': not bool(selected), 'updated_at': time.time()}
        if persist:
            write_json(path, saved)
    else:
        removed = set(load_policy(folder.parent, resolved=config).get('excluded_tasks', []))
        eligible = {(row['id'], row['revision']) for row in catalog['items']
                    if row.get('production_eligible') is not False}
        selected = [row for row in saved['selected'] if row['id'] not in removed
                    and (row['id'], row['revision']) in eligible]
        if selected != saved['selected']:
            retained = [row for row in saved['selected'] if row not in selected]
            saved = {**saved, 'selected': selected, 'version': saved['version'] + 1, 'updated_at': time.time(),
                     'unavailable_sources': [*saved.get('unavailable_sources', []), *retained],
                     'notice': 'Some selected revisions no longer qualify. Review the available sources.'}
            if persist:
                write_json(path, saved)
    return {**saved, 'selection_path': str(path), 'catalog_path': str(folder / 'catalog.json')}


# Check for concurrency conflicts using version numbers, validate the selected scene, and save the new session selection.
def save_selection(config, folder, session, catalog, value):
    current = load_selection(config, folder, session, catalog)
    if type(value.get('version')) is not int or value['version'] != current['version']:
        raise LibraryError('Scene selection changed in another window; refresh and retry', 409)
    selected = value.get('selected')
    if not isinstance(selected, list) or len(selected) > 1000 or type(value.get('allow_new_scenes')) is not bool:
        raise LibraryError('Invalid scene selection')
    if any(not isinstance(row, dict) or not isinstance(row.get('id'), str) or type(row.get('revision')) is not int
           for row in selected) or len({row['id'] for row in selected}) != len(selected):
        raise LibraryError('Invalid scene references')
    selected_sources(config, catalog, selected)
    previous = {(row['id'], row['revision']) for row in current['selected']}
    selected = distinct_selection(catalog['items'], selected, read_json(folder / 'duplicate-scenes.json', {}))
    root = Path(config['artifacts']).resolve()
    for row in selected:
        if (row['id'], row['revision']) in previous:
            continue
        try:
            observed = service_read(config, '/inspect', {'run_id': row['id'].split('.')[0]})
            task = next(task for task in observed['tasks'] if task['id'] == row['id'])
            if task['unit']['revision'] != row['revision']:
                raise ValueError('Scene revision changed')
            verified_scene(root, task)
        except (StopIteration, OSError, KeyError, TypeError, ValueError) as error:
            raise LibraryError('The formal acceptance receipt for this scene has expired; please refresh the scene library.', 409) from error
    saved = {'schema': SELECTION_SCHEMA, 'session_id': session, 'version': current['version'] + 1,
             'selected': [{key: row[key] for key in ('id', 'revision')} for row in selected],
             'allow_new_scenes': value['allow_new_scenes'], 'updated_at': time.time()}
    unavailable = [row for row in current.get('unavailable_sources', []) if row not in saved['selected']]
    if unavailable:
        saved['unavailable_sources'] = unavailable
    write_json(selection_file(folder, session), saved)
    return load_selection(config, folder, session, catalog)


# Handle scene library listing, selection, file, and artifact operations, unifying execution session and version access checks.
def operate(config, workspace, session, action='list', value=None, page=1, size=12, query='', origin='all',
            task_id=None, revision=None, file=None, *, project_catalog=None):
    folder = library_folder(workspace)
    if action in {'file', 'artifacts'}:
        catalog = read_json(folder / 'catalog.json', {'items': []})
        row = next((row for row in catalog['items'] if row['id'] == task_id), None)
        try:
            check_source(load_policy(workspace, resolved=config), task_id=task_id)
        except ValueError as error:
            raise LibraryError(str(error), 410) from error
        if not row or (not row['available'] and file != REFERENCE_IMAGE):
            raise LibraryError('The scene is not in this workspace library', 403)
        if revision is not None and row['revision'] != revision:
            raise LibraryError('This scene version changed; refresh the library', 409)
        return stage_artifacts(config, session, row['run_id'], row['task_id'], row['revision'], file,
                               run_ids=[row['run_id']])
    if action == 'save':
        with locked(folder):
            catalog = read_json(folder / 'catalog.json', {'schema': SCHEMA, 'items': []})
            return save_selection(config, folder, session, catalog, value)
    catalog = sync_catalog(config, folder, project_catalog=project_catalog)
    if action == 'selection':
        with locked(folder):
            selection = load_selection(config, folder, session, catalog)
            return {**selection, 'sources': selected_sources(config, catalog, selection['selected'])}
    selection = load_selection(config, folder, session, catalog, persist=False)
    items = catalog['items']
    duplicates = read_json(folder / 'duplicate-scenes.json', {})
    selection['selected'] = distinct_selection(items, selection['selected'], duplicates)
    selected_ids = {(row['id'], row['revision']) for row in selection['selected']}
    eligible = [row for row in items if row['production_eligible'] and row['available']]
    all_rows = distinct_scene_rows(items, duplicates, candidates=eligible)
    candidates = [row for row in eligible if
                  (origin == 'all' or
                   origin == 'selected' and (row['id'], row['revision']) in selected_ids or
                   origin in ('current', 'history') and
                   (row['origin_session'] == session) == (origin == 'current')) and
                  (not query or query.casefold() in
                   ' '.join([row['name'], row['id'], row['description'],
                             *(row.get('inventory') or {}).get('tags', [])]).casefold())]
    rows = distinct_scene_rows(items, duplicates, candidates=candidates, preferred=selected_ids)
    pages = max(1, (len(rows) + size - 1) // size)
    page = max(1, min(page, pages))
    return {'schema': SCHEMA, 'items': [public_media(config, row) for row in rows[(page - 1) * size:page * size]],
            'total': len(rows), 'all': len(all_rows), 'page': page, 'pages': pages,
            'selection': selection, 'catalog_path': str(folder / 'catalog.json')}


# Parse scene library CLI requests, load configurations, and output structured operation results.
def main(*, project_catalog=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--session', required=True)
    parser.add_argument('--action', choices=('list', 'save', 'selection', 'file', 'artifacts'), default='list')
    parser.add_argument('--value', default='{}')
    parser.add_argument('--page', type=int, default=1)
    parser.add_argument('--size', type=int, default=12)
    parser.add_argument('--query', default='')
    parser.add_argument('--origin', choices=('all', 'current', 'history', 'selected'), default='all')
    parser.add_argument('--task')
    parser.add_argument('--revision', type=int)
    parser.add_argument('--file')
    args = parser.parse_args()
    try:
        result = operate(load_workbench_config(args.config), args.workspace, args.session, args.action,
                         json.loads(args.value), max(1, args.page), max(1, min(24, args.size)), args.query,
                         args.origin, args.task, args.revision, args.file, project_catalog=project_catalog)
    except LibraryError as error:
        from capabilities.scene_library.command_errors import failure
        result = failure(error, status=error.status)
    except Exception as error:
        from capabilities.scene_library.command_errors import failure
        result = failure(error)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
