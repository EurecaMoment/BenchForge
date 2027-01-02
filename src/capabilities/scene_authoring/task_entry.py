"""Load only the individually mounted scene tools under Python isolated mode."""
import importlib.util
import os
from pathlib import Path
import runpy
import sys


def configure_native_workers():
    """Set the CPU budget before numerical libraries initialize their thread pools."""
    available = sorted(os.sched_getaffinity(0))
    budget = min(len(available), 12)
    if len(available) > budget:
        # Separate concurrent sandboxes even when all have PID 1 in their namespaces.
        offset = int.from_bytes(os.urandom(2), 'little') % len(available)
        os.sched_setaffinity(0, (available + available)[offset:offset + budget])
    for key in ('OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
        os.environ[key] = str(min(2, budget))
    os.environ['OMP_NUM_THREADS'] = str(budget)


class SceneTools:
    def __init__(self, files):
        self.modules = {Path(file).stem: file for file in files}

    def find_spec(self, fullname, path=None, target=None):
        if fullname in self.modules:
            return importlib.util.spec_from_file_location(fullname, self.modules[fullname])
        return None


if __name__ == "__main__":
    configure_native_workers()
    script = sys.argv.index("/run/benchforge-task.py")
    sys.meta_path.append(SceneTools(sys.argv[1:script]))
    del sys.argv[:script]
    runpy.run_path(sys.argv[0], run_name="__main__")
