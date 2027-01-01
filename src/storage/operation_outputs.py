"""Private operation output staging with descriptor-based workspace publication.

Only the trusted dispatcher creates a staging context. Public paths remain the
stable workspace paths used by receipts and database identities; capability code
writes into a private directory until the dispatcher publishes its projection.
"""

from contextlib import contextmanager
from contextvars import ContextVar
import json
import hashlib
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory

from storage.confined_files import copy_output, open_directory, open_read


_current = ContextVar('benchforge_operation_outputs', default=None)
_persistent = ContextVar('benchforge_persistent_outputs', default=())
_TEXT_SUFFIXES = {'.json', '.jsonl', '.md', '.txt', '.log', '.csv', '.yaml', '.yml'}


# Replace only the full prefix of known private staging directories, preserving similar names and normal resource references.
def _replace_prefix(value, source, destination):
    # A private stage is not a user-controlled file reference. Only translate
    # its exact directory prefix, including occurrences in diagnostic prose.
    return value.replace(source + '/', destination + '/').replace(source + '\\', destination + '\\') \
        if value != source else destination


# Map current operation staging paths to logical artifact paths after publication.
def logical_path(value):
    path = Path(value)
    for output in _outputs():
        try:
            return output.destination / path.relative_to(output.directory)
        except ValueError:
            continue
    return path


# Map registered logical artifact paths back to the current private staging directory.
def physical_path(value):
    path = Path(value)
    for output in _outputs():
        try:
            return output.directory / path.relative_to(output.destination)
        except ValueError:
            continue
    return path


# Collect effective output contexts for persistent runs and current operations based on nested priority.
def _outputs():
    current = _current.get()
    return (*reversed(_persistent.get()), *((current,) if current else ()))


def logical_value(value):
    """Translate only known staging prefixes; never infer or open resource paths."""
    if isinstance(value, dict):
        return {key: logical_value(child) for key, child in value.items()}
    if isinstance(value, list):
        return [logical_value(child) for child in value]
    if isinstance(value, tuple):
        return tuple(logical_value(child) for child in value)
    if isinstance(value, str):
        for output in _outputs():
            value = _replace_prefix(value, str(output.directory), str(output.destination))
    return value


# Recursively convert registered logical paths in structures to private paths available for current execution.
def physical_value(value):
    if isinstance(value, dict):
        return {key: physical_value(child) for key, child in value.items()}
    if isinstance(value, list):
        return [physical_value(child) for child in value]
    if isinstance(value, str):
        for output in _outputs():
            value = _replace_prefix(value, str(output.destination), str(output.directory))
    return value


# Obtain the workspace bound to the current operation; derive from standard directory structure if no output context exists.
def operation_workspace(directory):
    output = _current.get()
    return output.workspace if output else Path(directory).parents[1]


# Confirm that absolute paths are indeed within the private staging tree of the current operation, allowing internal consumption of unpublished artifacts.
def trusted_output_path(path):
    """Allow internal consumers to read this operation's own staged products."""
    candidate = Path(path)
    return any(candidate.is_absolute() and '..' not in candidate.parts
               and candidate.is_relative_to(output.directory)
               and candidate.resolve().is_relative_to(output.directory) for output in _outputs())



def is_projected_text(path, size):
    """Keep archive text and the workspace projection on the same file policy."""
    return Path(path).suffix.lower() in _TEXT_SUFFIXES and size <= 64 * 1024 * 1024

def projected_text(raw):
    """Canonical bytes for text published from a private operation directory."""
    for output in _outputs():
        raw = raw.replace(str(output.directory).encode(), str(output.destination).encode())
        raw = raw.replace(json.dumps(str(output.directory))[1:-1].encode(),
                          json.dumps(str(output.destination))[1:-1].encode())
    return raw


class OperationOutputs:
    # Save descriptors for workspace, publish directory, staging directory, and pinned target directory.
    def __init__(self, workspace, destination, directory, descriptor, publication_index=None):
        self.workspace = Path(workspace)
        self.destination = Path(destination)
        self.directory = Path(directory)
        self.descriptor = descriptor
        self.publication_index = publication_index
        self.published = {}
        self.suppressed = set()
        if publication_index and publication_index.is_file():
            try:
                self.published = json.loads(publication_index.read_text(encoding='utf-8'))
            except (ValueError, OSError):
                self.published = {}

    @staticmethod
    def version(info):
        return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]

    def projected_version(self, relative):
        try:
            with open_read(self.descriptor, relative) as stream:
                return self.version(os.fstat(stream.fileno()))
        except (OSError, PermissionError):
            return None

    @contextmanager
    def projection_source(self, relative, info):
        """Use the same path translation for comparison and publication."""
        with open_read(self.directory, relative) as source:
            if is_projected_text(relative, info.st_size):
                from io import BytesIO
                raw = projected_text(source.read())
                yield BytesIO(raw), len(raw)
            else:
                yield source, info.st_size

    def matches_projection(self, relative, info):
        """Metadata can collide for consecutive equal-length writes."""
        try:
            with self.projection_source(relative, info) as (source, limit), \
                    open_read(self.descriptor, relative) as destination:
                remaining = limit
                while True:
                    block_size = min(1024 * 1024, remaining + 1)
                    left, right = source.read(block_size), destination.read(block_size)
                    if left != right or len(left) > remaining:
                        return False
                    if not left:
                        return True
                    remaining -= len(left)
        except (OSError, PermissionError):
            return False

    def save_index(self):
        if self.publication_index is None:
            return
        temporary = self.publication_index.with_suffix('.tmp')
        temporary.write_text(json.dumps(self.published, separators=(',', ':')), encoding='utf-8')
        os.replace(temporary, self.publication_index)

    def publish(self, paths=None, *, trees=()):
        """Publish regular files atomically while holding the destination root."""
        changed = False
        if paths is None:
            walks = os.walk(self.directory, followlinks=False)
        else:
            candidates = {}
            for value in paths:
                path = Path(value)
                if path.is_relative_to(self.directory):
                    candidates.setdefault(path.parent, []).append(path.name)
            from itertools import chain
            roots = sorted(set(Path(value) for value in trees))
            selected = []
            for root in roots:
                if not root.is_relative_to(self.directory) or root == self.directory:
                    continue
                if root.is_symlink() or not root.resolve().is_relative_to(self.directory):
                    raise PermissionError('Operation outputs cannot contain linked directories')
                if root.is_dir() and not any(root.is_relative_to(parent) for parent in selected):
                    selected.append(root)
            walks = chain(((current, [], files) for current, files in candidates.items()
                           if not any(current.is_relative_to(root) for root in selected)),
                          *(os.walk(root, followlinks=False) for root in selected))
        try:
            for current, folders, files in walks:
                folders[:] = [name for name in folders if not name.startswith('.delivery-staging-')
                              and not (name.startswith('delivery-') and
                                       (Path(current) / name / '.delivery-staging-invalid').is_file())]
                for name in folders:
                    if (Path(current) / name).is_symlink():
                        raise PermissionError('Operation outputs cannot contain linked directories')
                # Publish the delivery receipt after its bundles. A failed
                # projection can resume without exposing an incomplete release.
                if 'delivery-receipt.json' in files:
                    files.remove('delivery-receipt.json')
                    files.append('delivery-receipt.json')
                for name in files:
                    if name in ('.execution.lock', '.item-quality-resume.json', '.item-quality-resume.jsonl'):
                        continue
                    path = Path(current) / name
                    if path in self.suppressed:
                        continue
                    if not stat.S_ISREG(path.lstat().st_mode):
                        raise PermissionError('Operation outputs must be regular files')
                    relative = path.relative_to(self.directory)
                    info = path.stat()
                    version = self.version(info)
                    previous = self.published.get(relative.as_posix())
                    if (previous and previous[0] == version and previous[1] is not None
                            and self.projected_version(relative) == previous[1]
                            and self.matches_projection(relative, info)):
                        continue
                    with self.projection_source(relative, info) as (source, limit):
                        copy_output(self.descriptor, source, relative, limit=limit)
                    projected = self.projected_version(relative)
                    if projected is None:
                        raise ValueError('Published artifact is no longer readable: ' + str(relative))
                    self.published[relative.as_posix()] = [version, projected]
                    changed = True
        finally:
            if changed:
                self.save_index()



def suppress_publication(paths):
    """Keep changed authority files from replacing an already published copy."""
    for output in _outputs():
        output.suppressed.update(path for value in paths
                                 if (path := physical_path(value)).is_relative_to(output.directory))


# Publish artifacts for all valid output contexts, making logical paths in subsequent database records accessible.
def publish_current(paths=None, *, trees=()):
    """Publish selected artifacts, or reconcile the full workspace projection."""
    if paths is not None:
        paths = tuple(physical_path(path) for path in paths)
    trees = tuple(physical_path(path) for path in trees)
    for output in _outputs():
        output.publish(paths, trees=trees)


def _persistent_directory(access, destination, config, kind):
    configured = (config or {}).get('artifacts') or os.environ.get('BENCHFORGE_ARTIFACTS')
    if not configured:
        raise ValueError('Scoped pipeline execution requires the service artifacts directory')
    authority = Path(configured).resolve() / '.benchforge-private/workspaces' / access.scope.workspace_id
    if authority.is_relative_to(Path(access.root_path).resolve()):
        raise PermissionError('Pipeline authority must be outside the writable conversation')
    identity = hashlib.sha256(str(destination).encode()).hexdigest()
    if kind not in ('pipeline-runs', 'native-requests'):
        raise ValueError('Unknown persistent output kind')
    directory = authority / kind / identity
    if kind == 'native-requests':
        parent_identity = hashlib.sha256(str(destination.parent).encode()).hexdigest()
        directory = authority / kind / parent_identity / destination.name
    return directory


@contextmanager
def persistent_run_view(destination, config=None):
    """Resolve committed receipts against the writer's files without locking or publishing."""
    from service_access.access_scope import current_access, workspace_path

    access = current_access()
    if access is None:
        yield Path(destination)
        return
    destination = workspace_path(logical_path(destination), must_exist=False)
    for active in reversed(_persistent.get()):
        if destination.is_relative_to(active.destination):
            yield active.directory / destination.relative_to(active.destination)
            return
    directory = _persistent_directory(access, destination, config, 'pipeline-runs')
    view = OperationOutputs(access.root_path, destination, directory, None)
    token = _persistent.set((*_persistent.get(), view))
    try:
        yield directory
    finally:
        _persistent.reset(token)


@contextmanager
def persistent_outputs(destination, config=None, *, kind='pipeline-runs'):
    """Keep resumable run bytes private; PostgreSQL remains state authority."""
    from service_access.access_scope import current_access, workspace_path
    access = current_access()
    if access is None:
        yield Path(destination)
        return
    destination = workspace_path(logical_path(destination), must_exist=False)
    # Nested recipes belong to the already locked private run tree. Giving
    # them an unrelated physical root would break parent stage-receipt reads
    # and resumed output bindings after this nested context exits.
    for active in reversed(_persistent.get()):
        if destination.is_relative_to(active.destination):
            directory = active.directory / destination.relative_to(active.destination)
            from storage.execution_lock import exclusive_run
            with exclusive_run(directory):
                yield directory
            return
    directory = _persistent_directory(access, destination, config, kind)
    directory.mkdir(parents=True, exist_ok=True)
    from storage.execution_lock import exclusive_run
    with exclusive_run(directory), open_directory(access.root_path, destination, create=True) as descriptor:
        index = directory.parent / (directory.name + '.publication.json')
        output = OperationOutputs(access.root_path, destination, directory, descriptor, index)
        token = _persistent.set((*_persistent.get(), output))
        try:
            yield directory
        finally:
            try:
                output.publish()
            finally:
                _persistent.reset(token)


# Establish private staging areas and fixed publication roots for scoped operations, securely publishing artifacts upon completion.
@contextmanager
def operation_outputs(workspace, operation, *, scoped, artifacts=None):
    destination = Path(workspace) / 'operations' / operation
    if not scoped:
        destination.mkdir(parents=True)
        yield destination
        return
    staging = None
    if artifacts:
        workspace_root = Path(workspace).resolve()
        artifact_root = Path(artifacts).resolve(strict=True)
        staging = artifact_root / '.benchforge-private' / 'operation-staging'
        if staging.resolve() != staging or staging.is_relative_to(workspace_root):
            raise PermissionError('Operation staging must stay under private service artifacts')
        staging.mkdir(mode=0o700, parents=True, exist_ok=True)
    # The trusted root is held before execution. Replacing operations/<id>
    # cannot redirect publication into a directory outside this conversation.
    with (open_directory(workspace, Path('operations') / operation, create=True) as descriptor,
          TemporaryDirectory(prefix='benchforge-operation-', dir=staging) as temporary):
        if Path(temporary).resolve().is_relative_to(Path(workspace).resolve()):
            raise RuntimeError('Operation staging must stay outside the task workspace')
        directory = Path(temporary) / 'operations' / operation
        directory.mkdir(parents=True)
        output = OperationOutputs(workspace, destination, directory, descriptor)
        token = _current.set(output)
        try:
            yield directory
        finally:
            try:
                output.publish()
            finally:
                _current.reset(token)
