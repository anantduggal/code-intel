"""A Flask URL builder refers to a view by its registered endpoint name."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator
from typing import cast

from code_intel.constants import MAY_RUN, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge
from pipeline.frameworks import pynotes
from pipeline.frameworks.base import EndpointHit
from pipeline.frameworks.context import FrameworkCtx, local_name
from pipeline.frameworks.pyindex import py_index
from pipeline.frameworks.python_web import router_arguments
from pipeline.frameworks.test_clients import TIER as TEST_CLIENT
from pipeline.package_names import ProjectFolders, pyproject, table
from pipeline.py_imports import PyImport, bound_by

_URL = "flask_url_for"
_CONSTRUCTORS = {"flask.Flask": "app", "flask.Blueprint": "blueprint", "quart.Quart": "app", "quart.Blueprint": "blueprint"}
_PACKAGES = {"flask", "quart"}
_URL_BUILDERS = {"flask.url_for", "quart.url_for"}
_BUILDER_IMPORTS = _URL_BUILDERS | _PACKAGES
_Object = tuple[str, str, str]  # file, enclosing function (empty at module scope), binding name


def link_flask_references(graph: KnowledgeGraph, ctx: FrameworkCtx, hits: Iterable[EndpointHit]) -> int:
    old = [e for e in graph.get_edges(EdgeType.REFERENCES) if (e.metadata or {}).get("reference_kind") == _URL]
    if old:
        graph.remove_edges(old)
    routes = [hit for hit in hits if hit.framework == "flask" and hit.handler_id is not None]
    if not _has_url_builder(ctx):
        return 0
    finder = _FlaskNames(ctx)
    edges = list(finder.edges(routes))
    for edge in edges:
        graph.add_edge(edge)
    return len(edges)


def _has_url_builder(ctx: FrameworkCtx) -> bool:
    """Skip framework note discovery when no source can call a Flask URL builder."""
    for fp in ctx.files("python"):
        for record in cast("list[PyImport]", ctx.noted(fp).get("py_imports", ())):
            package = (record.get("module_path") or "").partition(".")[0]
            if record.get("is_relative") or package not in _PACKAGES:
                continue
            if (
                _BUILDER_IMPORTS.intersection(bound_by(record).values())
                and b"url_for" in (ctx.source(fp) or b"")
                and ctx.note(fp, pynotes.flask_link_names).get("uses")
            ):
                return True
    return False


class _FlaskNames:
    def __init__(self, ctx: FrameworkCtx) -> None:
        self.ctx = ctx
        self.idx = py_index(ctx)
        self.notes = {fp: note for fp in ctx.files("python") if (note := ctx.note(fp, pynotes.flask_link_names))}
        self.scopes = {
            fp: {owner: (set(local), set(imported), dict(imports)) for owner, local, imported, imports in note.get("scopes", ())}
            for fp, note in self.notes.items()
        }
        self.rules: dict[str, dict[int, tuple[str | None, str]]] = {}
        self.objects: dict[_Object, tuple[str, str | None]] = {}
        self.unread = any(note.get("unread") for note in self.notes.values())
        self.mounts: dict[_Object, set[tuple[_Object, str]]] = defaultdict(set)
        self.bound_imports: dict[tuple[str, str], dict[str, tuple[str, int]]] = {}
        self.local_packages: dict[tuple[str, str], bool] = {}
        for fp, note in self.notes.items():
            rules = self.rules[fp] = {}
            for line, name, owner in note.get("rules", ()):
                rules[line] = ("", "") if line in rules else (name, owner)
            for name, constructor, blueprint, owner, line in note.get("objects", ()):
                kind = self.constructor(fp, owner, constructor, line)
                if kind is not None:
                    self.objects[(fp, owner, name)] = kind, blueprint
        for fp, note in self.notes.items():
            for receiver, child, _, _, owner, override, prefix, line in note.get("mounts", ()):
                parent_key = self.mounted_on(fp, owner, receiver, line)
                child_key = self.object_at(fp, owner, child, line)
                if child_key is None or self.objects[child_key][0] != "blueprint":
                    self.unread = True
                    continue
                name = self.objects[child_key][1] if override is None else override
                if parent_key is None or not name or prefix == "":
                    self.unread = True
                else:
                    self.mounts[child_key].add((parent_key, f"{prefix}.{name}" if prefix else name))

    def constructor(self, fp: str, owner: str, ref: str, line: int) -> str | None:
        """A proven framework constructor, including an in-repository subclass of one."""
        if (kind := _CONSTRUCTORS.get(self.framework_name(fp, owner, ref, line))) is not None:
            return kind
        if self.scoped_import(fp, owner, ref, line) is not None:
            return None
        cls = self.idx.resolve(fp, ref)
        if cls is None or cls.kind != NodeKind.CLASS:
            return None
        for base in self.idx.lineage(cls):
            for _, written in self.ctx.base_refs(base):
                if (kind := _CONSTRUCTORS.get(self.framework_name(base.file_path, "", written, base.start_line or 0))) is not None:
                    return kind
        return None

    def mounted_on(self, fp: str, owner: str, ref: str, line: int) -> _Object | None:
        if (obj := self.object_at(fp, owner, ref, line)) is not None:
            return obj
        param = next((place for local, place, _ in self.ctx.note(fp, pynotes.parameters).get(ref, ()) if local == owner), None)
        function = self.ctx.symbol(fp, owner) if owner else None
        if param is None or function is None:
            return None
        calls = self.ctx.calls_to(function.id)
        expected = {(caller, line) for caller, lines in calls.items() for line in lines}
        received: dict[tuple[str, int], set[_Object | None]] = defaultdict(set)
        for caller, line, given in router_arguments(self.ctx, calls, owner, ref, param):
            scopes = [(end - start, local) for local, start, end in self.notes.get(caller, {}).get("ranges", ()) if start <= line <= end]
            around = min(scopes)[1] if scopes else ""
            received[caller, line].add(self.object_at(caller, around, given, line) if given is not None else None)
        candidates = set().union(*received.values())
        if received.keys() == expected and len(candidates) == 1:
            return next(iter(candidates))
        return None

    def import_bindings(self, fp: str, owner: str) -> dict[str, tuple[str, int]]:
        key = fp, owner
        if key not in self.bound_imports:
            direct = self.scopes.get(fp, {}).get(owner, (set(), set(), {}))[2]
            choices: dict[str, dict[str, int]] = defaultdict(dict)
            for record in cast("list[PyImport]", self.ctx.noted(fp).get("py_imports", ())):
                line = record.get("line", 0)
                if owner and (not record.get("deferred") or line not in direct):
                    continue
                if not owner and record.get("deferred"):
                    continue
                if record.get("is_star"):
                    choices.clear()
                    break
                for local, written in bound_by(record).items():
                    name = "" if record.get("branch") or (owner and not direct[line]) else written
                    choices[local].setdefault(name, line)
            self.bound_imports[key] = {
                local: (name, line) for local, options in choices.items() if len(options) == 1 for name, line in options.items() if name
            }
        return self.bound_imports[key]

    def nonimport_bindings(self, fp: str) -> list[str]:
        return self.notes[fp].get("bound", []) if fp in self.notes else self.ctx.note(fp, pynotes.module_bindings)

    def binding_in_scope(self, fp: str, owner: str, ref: str, line: int) -> str | None:
        """None leaves an outer binding visible. An empty result means a local binding is unproven."""
        head = ref.partition(".")[0]
        local, imported, _ = self.scopes.get(fp, {}).get(owner, (set(), set(), {}))
        if head in local:
            return ""
        if head in imported:
            return _imported(self.import_bindings(fp, owner), ref, line)
        return None

    def scoped_import(self, fp: str, owner: str, ref: str, line: int) -> str | None:
        while owner:
            binding = self.binding_in_scope(fp, owner, ref, line)
            if binding is not None:
                return binding
            owner = owner.rpartition(".")[0]
        return None

    def framework_name(self, fp: str, owner: str, ref: str, line: int) -> str:
        resolved = self.scoped_import(fp, owner, ref, line)
        if resolved is None:
            if ref.partition(".")[0] in self.nonimport_bindings(fp):
                return ""
            resolved = _imported(self.import_bindings(fp, ""), ref)
        package = resolved.partition(".")[0]
        return resolved if package in _PACKAGES and self.is_framework_package(package, fp) else ""

    def is_framework_package(self, package: str, fp: str) -> bool:
        module = self.ctx.py_module_file(package, fp)
        if module is None:
            return True
        key = package, module
        if key not in self.local_packages:
            self.local_packages[key] = self.is_framework_distribution(package, module)
        return self.local_packages[key]

    def is_framework_distribution(self, package: str, module: str) -> bool:
        """A local module counts when the project's distribution actually installs that package."""
        if module.rsplit("/", 2)[-2:] != [package, "__init__.py"]:
            return False
        for mount, root in self.ctx.roots:
            if module.startswith(mount):
                path = module.removeprefix(mount)
                folders = ProjectFolders(root)
                project = folders.around(path)
                name = table(pyproject(root, root / project), "project").get("name")
                package_dir = path.rpartition("/")[0]
                install_from = package_dir.rpartition("/")[0]
                return isinstance(name, str) and name.casefold() == package and folders.installs(install_from, package)
        return False

    def object_at(self, fp: str, owner: str, ref: str, line: int) -> _Object | None:
        binding = None
        while owner:
            local = (fp, owner, ref)
            if local in self.objects:
                return local
            binding = self.binding_in_scope(fp, owner, ref, line)
            if binding is not None:
                break
            owner = owner.rpartition(".")[0]
        seen: set[tuple[str, str]] = set()
        while (fp, ref) not in seen:
            seen.add((fp, ref))
            if binding is None:
                if (module := (fp, "", ref)) in self.objects:
                    return module
                if ref.partition(".")[0] in self.nonimport_bindings(fp):
                    return None
                binding = _imported(self.import_bindings(fp, ""), ref)
            without_dots = binding.lstrip(".")
            if without_dots != binding:
                binding = self.ctx.py_resolve_relative(fp, len(binding) - len(without_dots), without_dots)
            module_name, _, name = binding.rpartition(".")
            target = self.ctx.py_module_file(module_name, fp) if module_name else None
            if target is None:
                return None
            fp, ref, binding = target, name, None
        return None

    def namespaces(self, obj: _Object, seen: frozenset[_Object] = frozenset()) -> set[tuple[_Object, str]]:
        if obj in seen:
            return set()
        if self.objects[obj][0] == "app":
            return {(obj, "")}
        result = set()
        for parent, own in self.mounts.get(obj, ()):
            parents = self.namespaces(parent, seen | {obj})
            if not parents:
                self.unread = True
            result.update((app, f"{above}.{own}" if above else own) for app, above in parents)
        return result

    def edges(self, routes: Iterable[EndpointHit]) -> Iterator[Edge]:
        names: dict[tuple[_Object, str], set[str]] = defaultdict(set)
        contexts: dict[tuple[str, str], set[tuple[_Object, str]]] = defaultdict(set)
        # Client requests dispatch through the app. An ordinary call can run
        # the same view under a different request context.
        direct = {
            edge.target_id
            for edge in self.ctx.graph.get_edges(EdgeType.CALLS)
            if (edge.metadata or {}).get("resolution_tier") != TEST_CLIENT
        }
        unknown: set[tuple[str, str]] = set()
        declared = {(hit.file_path, hit.line, cast("str | None", hit.metadata.get("router")), hit.handler_id): "" for hit in routes}
        for fp, note in self.notes.items():
            for receiver, local, line in note.get("named", ()):
                symbol = self.ctx.symbol(fp, local)
                declared[fp, line, receiver, symbol.id if symbol else None] = local
        for (fp, line, receiver, target), local in declared.items():
            handler = self.ctx.graph.get_node(target) if target is not None else None
            if not receiver or not (handler or local):
                continue
            name, owner = self.rules.get(fp, {}).get(line, ("", local.rpartition(".")[0]))
            obj = self.object_at(fp, owner, receiver, line)
            key = (handler.file_path, local_name(handler)) if handler else (fp, local)
            if obj is None or not (places := self.namespaces(obj)):
                unknown.add(key)
                continue
            if handler and handler.id in direct:
                unknown.add(key)
            contexts[key].update(places)
            if handler and name != "":
                endpoint = name or key[1].rpartition(".")[2]
                for app, space in places:
                    names[app, f"{space}.{endpoint}" if space else endpoint].add(handler.id)

        for fp, note in self.notes.items():
            for ref, endpoint, local, scope, line in note.get("uses", ()):
                places = contexts.get((fp, scope))
                if not places or (fp, scope) in unknown:
                    continue
                if self.framework_name(fp, scope, ref, line) not in _URL_BUILDERS or (owner := self.ctx.symbol(fp, local)) is None:
                    continue
                if endpoint.startswith(".") and any(not space for _, space in places):
                    continue
                resolved = {(app, space + endpoint if endpoint.startswith(".") else endpoint) for app, space in places}
                if not all(names.get(key) for key in resolved):
                    continue
                candidates = {target for key in resolved for target in names[key]}
                if len(candidates) != 1:
                    continue
                endpoints = {name for _, name in resolved}
                if len(endpoints) == 1:
                    endpoint = next(iter(endpoints))
                target = next(iter(candidates))
                yield Edge(
                    source_id=owner.id,
                    target_id=target,
                    type=EdgeType.REFERENCES,
                    confidence=MAY_RUN if self.unread else 1.0,
                    metadata={
                        "reference_kind": _URL,
                        "endpoint": endpoint,
                        "source_line": line,
                    },
                )


def _imported(imports: dict[str, tuple[str, int]], ref: str, before: int | None = None) -> str:
    head, dot, rest = ref.partition(".")
    if (binding := imports.get(head)) is None or (before is not None and binding[1] >= before):
        return ""
    return binding[0] + dot + rest
