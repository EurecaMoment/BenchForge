"""Keep documented source layering and module dependencies acyclic."""

import ast
from pathlib import Path
import unittest


class SourceBoundaryTests(unittest.TestCase):
    # Verify own modules adhere to hierarchical import boundaries and the module dependency graph has no cycles.
    def test_modules_follow_layering_without_import_cycles(self):
        root = Path(__file__).resolve().parents[1] / "src"
        modules = {}
        for base in ("capabilities", "database", "storage", "service_access", "pipelines", "server"):
            for file in (root / base).rglob("*.py"):
                name = ".".join(file.relative_to(root).with_suffix("").parts)
                modules[name.removesuffix(".__init__")] = file
        graph = {name: set() for name in modules}
        for name, file in modules.items():
            nodes = list(ast.walk(ast.parse(file.read_text(encoding="utf-8"))))
            importlib_names = {'importlib'}
            import_functions = {'__import__'}
            for node in nodes:
                if isinstance(node, ast.Import):
                    importlib_names.update(alias.asname or alias.name for alias in node.names
                                           if alias.name == 'importlib')
                elif isinstance(node, ast.ImportFrom) and node.module == 'importlib' and not node.level:
                    import_functions.update(alias.asname or alias.name for alias in node.names
                                            if alias.name == 'import_module')
            for node in nodes:
                if isinstance(node, ast.Import):
                    targets = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    base = node.module or ""
                    if node.level:
                        parent = (
                            name.split(".") if file.name == "__init__.py" else name.split(".")[:-1]
                        )
                        base = ".".join(
                            parent[: len(parent) - node.level + 1] + ([base] if base else [])
                        )
                    targets = [base, *(base + "." + alias.name for alias in node.names)]
                elif (isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant)
                      and isinstance(node.args[0].value, str)
                      and (isinstance(node.func, ast.Name) and node.func.id in import_functions
                           or isinstance(node.func, ast.Attribute) and node.func.attr == 'import_module'
                           and isinstance(node.func.value, ast.Name) and node.func.value.id in importlib_names)):
                    target = node.args[0].value
                    if target.startswith('.'):
                        from importlib.util import resolve_name
                        package = name if file.name == '__init__.py' else name.rpartition('.')[0]
                        target = resolve_name(target, package)
                    targets = [target]
                else:
                    continue
                graph[name].update(
                    target for target in targets if target in modules and target != name
                )
                if name.startswith("database.") and name != "database.__main__":
                    self.assertFalse(any(target.split(".")[0] in {
                        "storage", "capabilities", "pipelines", "server", "dsh", "ui",
                        "service_access",
                    } for target in targets), f"Domain dependency in database infrastructure: {name}")
                if name.startswith("storage."):
                    self.assertFalse(any(target.startswith("capabilities.") for target in targets),
                                     f"Business rule imported into persistence: {name}")
                if name.startswith("capabilities.task_catalog."):
                    self.assertFalse(any(target.startswith(("capabilities.dataset_authoring.",
                                                            "capabilities.evaluation.")) for target in targets),
                                     f"Catalog imported an execution implementation: {name}")
                if name.startswith("capabilities.dataset_authoring."):
                    self.assertFalse(any(target.startswith("capabilities.evaluation.") for target in targets),
                                     f"Dataset authoring imported its evaluator: {name}")
                if name.startswith("capabilities.scene_authoring."):
                    self.assertFalse(any(target.startswith("capabilities.isaac_sim.") for target in targets),
                                     f"Scene contract imported a simulator implementation: {name}")
                if name.split(".")[0] in {"capabilities", "storage", "service_access"}:
                    self.assertFalse(
                        any(
                            target.split(".")[0] in {"pipelines", "server", "dsh", "ui"}
                            for target in targets
                        ),
                        f"Entry-layer dependency in {name}: {targets}",
                    )
        visited, active = set(), []

        # Deeply traverse the import graph tracking active paths, reporting the full dependency chain upon cycle detection.
        def visit(name):
            self.assertNotIn(name, active, "Import cycle: " + " -> ".join([*active, name]))
            if name in visited:
                return
            active.append(name)
            for target in graph[name]:
                visit(target)
            active.pop()
            visited.add(name)

        for name in graph:
            visit(name)
