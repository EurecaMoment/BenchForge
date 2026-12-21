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


# 只替换已知私有暂存目录的完整前缀，保留相似名称和普通资源引用。
def _replace_prefix(value, source, destination):
    # A private stage is not a user-controlled file reference. Only translate
    # its exact directory prefix, including occurrences in diagnostic prose.
    return value.replace(source + '/', destination + '/').replace(source + '\\', destination + '\\') \
        if value != source else destination


# 将当前操作暂存路径映射为发布后的逻辑产物路径。
def logical_path(value):
    path = Path(value)
    for output in _outputs():
        try:
            return output.destination / path.relative_to(output.directory)
        except ValueError:
            continue
    return path


# 将已登记逻辑产物路径映射回当前私有暂存目录。
def physical_path(value):
    path = Path(value)
    for output in _outputs():
        try:
            return output.directory / path.relative_to(output.destination)
        except ValueError:
            continue
    return path


# 按嵌套优先级收集持久运行与当前操作的有效输出上下文。
def _outputs():
    current = _current.get()
    return (*reversed(_persistent.get()), *((current,) if current else ()))


# 递归转换结构中的已知暂存前缀，不推断或打开用户资源路径。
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


# 递归把结构中的已登记逻辑路径转换为当前执行可用的私有路径。
def physical_value(value):
    if isinstance(value, dict):
        return {key: physical_value(child) for key, child in value.items()}
    if isinstance(value, list):
        return [physical_value(child) for child in value]
    if isinstance(value, str):
        for output in _outputs():
            value = _replace_prefix(value, str(output.destination), str(output.directory))
    return value


# 取得当前操作绑定的工作区；无输出上下文时按标准目录结构推导。
def operation_workspace(directory):
    output = _current.get()
    return output.workspace if output else Path(directory).parents[1]


# 确认绝对路径确实位于本次操作的私有暂存树内，允许内部消费尚未发布的产物。
def trusted_output_path(path):
    """Allow internal consumers to read this operation's own staged products."""
    candidate = Path(path)
    return any(candidate.is_absolute() and '..' not in candidate.parts
               and candidate.is_relative_to(output.directory)
               and candidate.resolve().is_relative_to(output.directory) for output in _outputs())


class OperationOutputs:
    # 保存工作区、发布目录、暂存目录及已固定的目标目录描述符。
    def __init__(self, workspace, destination, directory, descriptor, publication_index=None):
        self.workspace = Path(workspace)
        self.destination = Path(destination)
        self.directory = Path(directory)
        self.descriptor = descriptor
        self.publication_index = publication_index
        self.published = {}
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
            if relative.suffix.lower() in _TEXT_SUFFIXES and info.st_size <= 64 * 1024 * 1024:
                from io import BytesIO
                raw = source.read()
                for output in _outputs():
                    raw = raw.replace(str(output.directory).encode(), str(output.destination).encode())
                    raw = raw.replace(json.dumps(str(output.directory))[1:-1].encode(),
                                      json.dumps(str(output.destination))[1:-1].encode())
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

    # 遍历并原子发布普通产物文件，拒绝链接目录和非普通文件。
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
                folders[:] = [name for name in folders if not name.startswith('.delivery-staging-')]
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



# 将所有有效输出上下文的产物发布，使后续数据库记录中的逻辑路径可访问。
def publish_current(paths=None, *, trees=()):
    """Publish selected artifacts, or reconcile the full workspace projection."""
    if paths is not None:
        paths = tuple(physical_path(path) for path in paths)
    trees = tuple(physical_path(path) for path in trees)
    for output in _outputs():
        output.publish(paths, trees=trees)


# 将可恢复运行文件保存在私有目录，重用嵌套运行上下文并维持数据库的状态权威。
@contextmanager
def persistent_outputs(destination, config=None, *, kind='pipeline-runs'):
    """Keep resumable run bytes private; PostgreSQL remains state authority."""
    from service_access.access_scope import current_access, workspace_path
    access = current_access()
    if access is None:
        yield Path(destination)
        return
    destination = logical_path(destination)
    destination = workspace_path(destination, must_exist=False)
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


# 为有作用域的操作建立私有暂存区和固定发布根，结束时安全发布产物。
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
