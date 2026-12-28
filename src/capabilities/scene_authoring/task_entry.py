"""Load only the individually mounted scene tools under Python isolated mode."""
import importlib.util
from pathlib import Path
import runpy
import sys


class SceneTools:
    def __init__(self, files):
        self.modules = {Path(file).stem: file for file in files}

    def find_spec(self, fullname, path=None, target=None):
        if fullname in self.modules:
            return importlib.util.spec_from_file_location(fullname, self.modules[fullname])
        return None


if __name__ == "__main__":
    script = sys.argv.index("/run/benchforge-task.py")
    sys.meta_path.append(SceneTools(sys.argv[1:script]))
    del sys.argv[:script]
    runpy.run_path(sys.argv[0], run_name="__main__")
