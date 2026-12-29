"""Static collection facts for the explicit Python files a report hands to pytest."""

from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import replace
from pathlib import PurePosixPath

from code_intel.advanced.graphview import GraphView
from code_intel.advanced.resolve import NodeInfo
from code_intel.advanced.tests_for import file_id, is_fixture, is_test_case
from pipeline.call_tracer import _merged
from pipeline.package_names import TestNames, pytest_names
from pipeline.source import python_tree

_DEFAULT = TestNames(("test",), ("Test",), False)
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _excluded(body: list[ast.stmt]) -> bool:
    """A module or class may explicitly ask pytest to leave it out."""
    for statement in reversed(body):
        if isinstance(statement, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__test__" for t in statement.targets):
            return isinstance(statement.value, ast.Constant) and statement.value.value is False
        if isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name) and statement.target.id == "__test__":
            if statement.value is not None:
                return isinstance(statement.value, ast.Constant) and statement.value.value is False
    return False


def _bindings(body: list[ast.stmt]) -> dict[str, ast.stmt]:
    found: dict[str, ast.stmt] = {}
    for statement in body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found[statement.name] = statement
        elif isinstance(statement, (ast.Import, ast.ImportFrom)):
            for alias in statement.names:
                found[alias.asname or alias.name.partition(".")[0]] = statement
        elif isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name):
                    found[target.id] = statement
        elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name) and statement.value is not None:
            found[statement.target.id] = statement
    return found


def _understood(body: list[ast.stmt], names: TestNames, *, module: bool) -> bool:
    """Whether this suite only defines bindings the static collector can account for."""
    for statement in body:
        match statement:
            case ast.If(
                test=ast.Compare(left=ast.Name(id="__name__"), ops=[ast.Eq()], comparators=[ast.Constant(value="__main__")]),
                orelse=[],
            ) if module:
                continue
            case ast.FunctionDef() | ast.AsyncFunctionDef() | ast.Pass() | ast.Expr(value=ast.Constant()):
                continue
            case ast.ClassDef() if module:
                continue
            case ast.ImportFrom(names=aliases):
                if not module or any(alias.name == "*" for alias in aliases):
                    return False
            case ast.Import() if module:
                continue
            case ast.Assign(value=value) | ast.AnnAssign(value=value):
                targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
                for target in targets:
                    if not isinstance(target, ast.Name):
                        return False
                    if (
                        value is not None
                        and not isinstance(value, ast.Constant)
                        and (target.id in ("__test__", "__init__", "__new__") or names.function(target.id) or names.class_(target.id, ()))
                    ):
                        return False
            case _:
                return False
    return True


class PythonCollection:
    def __init__(self, view: GraphView, read: Callable[[str], str | None]) -> None:
        self.view, self.read = view, read
        self._trees: dict[str, ast.Module | None] = {}
        self._settings: dict[PurePosixPath, TestNames] = {}
        self._cases: dict[str, tuple[dict[str, str], bool]] = {}
        self._fixtures: dict[str, set[str]] = {}
        self._classes: dict[str, ast.ClassDef | None] = {}
        self._orders: dict[str, list[str]] = {}
        self._descendants: dict[str, list[str]] = {}

    def collected(self, node: NodeInfo) -> list[NodeInfo]:
        """The runnable cases that use this graph definition, in the files pytest collects them from."""
        if node.kind == "File":
            return [node] if self.discovers(node.file_path) and not self.collection(node.file_path)[1] else []
        if node.kind not in ("Function", "Method"):
            return []
        owners = [node.id]
        paths = {node.file_path}
        if node.kind == "Method":
            path, qualified, _ = node.id.rsplit(":", 2)
            owners = self._subclasses(f"{path}:{qualified.rsplit('.', 1)[0]}:Class")
            paths.update(owner.rsplit(":", 2)[0] for owner in owners)
        paths.update(path for _, _, path in self.view.importers(owners))
        cases = []
        for path in sorted(paths):
            if not self.discovers(path):
                continue
            names, complete = self.collection(path)
            if path == node.file_path and not complete and node.qualified not in names:
                if is_test_case(node) and node.qualified not in self._fixture_names(path):
                    cases.append(node)
            for name, declaration in names.items():
                if declaration != node.id:
                    continue
                case_id = f"{path}:{name}:{node.kind}"
                if case_id == node.id:
                    cases.append(node)
                else:
                    cases.append(
                        replace(
                            node,
                            id=case_id,
                            file_path=path,
                            name=name.rsplit(".", 1)[-1],
                            is_test=True,
                            start_line=node.start_line if path == node.file_path else None,
                            end_line=node.end_line if path == node.file_path else None,
                        )
                    )
        return cases

    def discovers(self, path: str) -> bool:
        return path.endswith(".py") and self._names(PurePosixPath(path).parent).file(path)

    def may_collect(self, path: str) -> bool:
        cases, complete = self.collection(path)
        return bool(cases) or not complete

    def collection(self, path: str) -> tuple[dict[str, str], bool]:
        """Runnable names and whether the file's collection is fully accounted for."""
        if path not in self._cases:
            self._cases[path] = self._cases_of(path)
        return self._cases[path]

    def _subclasses(self, owner: str) -> list[str]:
        """The owner and its descendants, found from the graph's inheritance edges."""
        if owner not in self._descendants:
            descendants = [owner]
            seen = {owner}
            frontier = [owner]
            while frontier:
                edges = self.view.reverse_edges(frontier, ("EXTENDS",), {})
                found = {child for child, _, edge in edges if edge.type == "EXTENDS"} - seen
                seen.update(found)
                frontier = sorted(found)
                descendants.extend(frontier)
            self._descendants[owner] = descendants
        return self._descendants[owner]

    def _tree(self, path: str) -> ast.Module | None:
        if path not in self._trees:
            text = self.read(path)
            try:
                self._trees[path] = python_tree(text.removeprefix("\ufeff")) if text is not None else None
            except (SyntaxError, ValueError):
                self._trees[path] = None
        return self._trees[path]

    def _names(self, folder: PurePosixPath) -> TestNames:
        if folder not in self._settings:
            names = pytest_names(lambda name: self.read((folder / name).as_posix()))
            self._settings[folder] = names if names is not None else (_DEFAULT if folder == folder.parent else self._names(folder.parent))
        return self._settings[folder]

    def _fixture_names(self, path: str) -> set[str]:
        if path not in self._fixtures:
            nodes = self.view.in_files([path], ["Function", "Method"])
            fid = file_id(path)
            metadata = self.view.field([fid], "metadata").get(fid)
            ids = {nid for nid, decorators in self.view.field(nodes, "decorators").items() if is_fixture(decorators, lambda: metadata)}
            self._fixtures[path] = {node.qualified for node in self.view.infos(ids).values()}
        return self._fixtures[path]

    def _cases_of(self, path: str) -> tuple[dict[str, str], bool]:
        tree = self._tree(path)
        if tree is None:
            return {}, False
        names = self._names(PurePosixPath(path).parent)
        complete = _understood(tree.body, names, module=True)
        if _excluded(tree.body):
            return {}, complete
        fixtures = self._fixture_names(path)
        cases: dict[str, str] = {}
        bindings = _bindings(tree.body)
        for statement in bindings.values():
            if isinstance(statement, _FUNCTIONS) and names.function(statement.name) and statement.name not in fixtures:
                cases[statement.name] = f"{path}:{statement.name}:Function"
            elif isinstance(statement, ast.ClassDef):
                ident = f"{path}:{statement.name}:Class"
                self._classes[ident] = statement
                methods, known = self._class_cases(statement.name, ident, names)
                cases.update(methods)
                complete &= known
        imported = [
            (local, target)
            for local, target in self.view.imported_symbols(file_id(path))
            if isinstance(bindings.get(local), ast.ImportFrom)
        ]
        known_imports = {local for local, _ in imported}
        if any(
            isinstance(statement, (ast.Import, ast.ImportFrom)) and (names.function(local) or names.class_(local, ()))
            for local, statement in bindings.items()
            if local not in known_imports
        ):
            complete = False
        targets = self.view.infos(target for _, target in imported)
        for local, target in imported:
            node = targets.get(target)
            if node is None:
                continue
            if node.kind == "Function" and names.function(local) and node.qualified not in self._fixture_names(node.file_path):
                cases[local] = target
            elif node.kind == "Class":
                methods, known = self._class_cases(local, target, names)
                cases.update(methods)
                complete &= known
        return cases, complete

    def _definition(self, ident: str) -> ast.ClassDef | None:
        if ident not in self._classes:
            node = self.view.infos([ident]).get(ident)
            tree = self._tree(node.file_path) if node is not None and node.file_path else None
            found = None
            if tree is not None and node is not None:
                found = next(
                    (
                        definition
                        for definition in ast.walk(tree)
                        if isinstance(definition, ast.ClassDef) and definition.lineno == node.start_line
                    ),
                    None,
                )
            self._classes[ident] = found
        return self._classes[ident]

    def _class_order(self, ident: str, visiting: frozenset[str] = frozenset()) -> list[str]:
        if ident in visiting:
            return []
        if ident not in self._orders:
            bases = list(self.view.base_positions(ident))
            orders = [self._class_order(base, visiting | {ident}) for base in bases]
            order, invalid = _merged(ident, bases, orders)
            self._orders[ident] = [] if invalid else order
        return self._orders[ident]

    def _class_cases(self, local: str, ident: str, names: TestNames) -> tuple[dict[str, str], bool]:
        definition = self._definition(ident)
        if definition is None:
            return {}, False
        if not names.class_(local, ()) and not definition.bases:
            return {}, not definition.decorator_list and not definition.keywords
        order = self._class_order(ident)
        members: dict[str, tuple[str, ast.stmt]] = {}
        bases = []
        complete = bool(order)
        for item in order:
            if (definition := self._definition(item)) is None:
                complete = False
                continue
            bases.extend(map(ast.unparse, definition.bases))
            complete &= (
                len(set(self.view.base_positions(item).values())) == len(definition.bases)
                and not definition.decorator_list
                and not definition.keywords
                and _understood(definition.body, names, module=False)
            )
            for name, statement in _bindings(definition.body).items():
                members.setdefault(name, (item, statement))
        unittest = any(base.rsplit(".", 1)[-1].endswith("TestCase") for base in bases)
        if "__test__" in members and _excluded([members["__test__"][1]]):
            return {}, complete
        if not names.class_(local, bases) or (not unittest and ("__init__" in members or "__new__" in members)):
            return {}, complete
        matches = _DEFAULT.function if unittest else names.function
        cases = {}
        for name, (owner, statement) in members.items():
            if matches(name) and isinstance(statement, _FUNCTIONS):
                path, qualified, _ = owner.rsplit(":", 2)
                if f"{qualified}.{name}" not in self._fixture_names(path):
                    cases[f"{local}.{name}"] = f"{path}:{qualified}.{name}:Method"
        if unittest and not cases and (run := members.get("runTest")) is not None and isinstance(run[1], _FUNCTIONS):
            path, qualified, _ = run[0].rsplit(":", 2)
            cases[f"{local}.runTest"] = f"{path}:{qualified}.runTest:Method"
        return cases, complete
