"""Reserve headroom on the filesystem that receives scene artifacts."""
from shutil import disk_usage


class ArtifactStoragePressure(RuntimeError):
    code = 'artifact_storage_pressure'

    def __init__(self, free_bytes, required_bytes):
        self.free_bytes = free_bytes
        self.required_bytes = required_bytes
        super().__init__(f'Production artifact storage has {free_bytes} bytes free. '
                         f'Free at least {required_bytes - free_bytes} more bytes before submitting new work.')


def artifact_reserve(config):
    value = config.get('minimum_artifact_free_bytes', 1024 ** 3)
    if type(value) is not int or value < 0:
        raise ValueError('minimum_artifact_free_bytes must be a nonnegative integer')
    return value


def require_artifact_space(root, reserve):
    free = disk_usage(root).free
    if free < max(1, reserve):
        raise ArtifactStoragePressure(free, max(1, reserve))
