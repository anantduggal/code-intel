"""The node a type written in a Python file names: one resolution for a base class (heritage: EXTENDS, IMPLEMENTS) and
for an annotation (type analysis: USES_TYPE), on the import index and class resolver call tracing uses.

So a base class and a call's receiver resolve alike. ``class AliasedGroup(click.Group)`` in a click example names the
class ``click/core.py:Group`` through the package's re-export, the class call tracing already dispatches through;
heritage and type analysis used to keep a copy of an older import index that binds no name for ``import click``, and
named an ExternalModule ``click`` instead, inside click's own repository.

- ``Name``: the class of the file that Python sees from there (``pipeline.class_scope``), else what the file's imports
  bind to it (a class, function, constant or external module), else an ExternalModule placeholder of that name (a
  builtin, or a name defined nowhere). A type can be written with a variable of a module (``Reply = Order | Item``): ``behind`` has the
  types that it stands for.
- ``mod.Name`` (or deeper): the class call tracing resolves it to; else, ``mod`` being an external module, that module;
  else, ``mod`` unbound, a placeholder named after it.
- None when the name is first-party but no class (``pkg.missing``, a module named as a type): unknown, not a wrong
  edge.

A class read through another file (a package's re-export) makes that file a type source of the file being resolved,
so an incremental build re-runs these stages there when the re-export changes (``KnowledgeGraph.files_reading``).
"""

from __future__ import annotations

import functools
from collections.abc import Mapping
from pathlib import Path

from tree_sitter import Node as SyntaxNode

from code_intel.constants import BUILTIN_TYPE_SKIP, MAY_RUN, TYPE_WRAPPERS, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.call_tracer import class_resolver

#: What says nothing of the code where a type names it.
_SAYS_NOTHING = BUILTIN_TYPE_SKIP | TYPE_WRAPPERS | {"Annotated"}


class TypeNames:
    """Resolve type text in a file to a node id (see the module docstring), creating ExternalModule placeholders as
    needed; ``record_sources`` then adds the files each resolution read to the graph's type sources."""

    def __init__(self, graph: KnowledgeGraph, repo_path: Path) -> None:
        self._graph = graph
        self._classes = class_resolver(graph, repo_path)
        self._externals = {n.id.split(":", 2)[1]: n for n in graph.iter_nodes() if n.kind == NodeKind.EXTERNAL_MODULE}
        self._read: dict[str, set[str]] = {}

    @property
    def imports(self) -> Mapping[tuple[str, str], str]:
        """(file, local name) -> node id: what each file's imports bind, as call tracing reads them."""
        return self._classes.imports

    def resolve(self, text: str, user: Node, *, runs_in_order: bool = False, inside: bool = False) -> dict[str, float]:
        """The node ``text`` names where ``user`` is defined, with the confidence of the link to it; none for a
        first-party name of no class, and all it may be, none of them certain, when imports in different branches bind
        the name. A variable that is another name for a class (``Old = Order``) is one of its users' types, and so is that class.
        ``runs_in_order`` for a base class, which is read as the ``class`` statement runs; ``inside`` for what its body writes, where
        the imports of the body count, too."""

        def target() -> str | None:
            if "." in text:
                return self._dotted(text, user, runs_in_order)
            found = self._classes.in_scope(user, text, runs_in_order=runs_in_order)
            if found is None:
                return self._external(text) if runs_in_order or self.behind(text, user.file_path) is None else None
            return None if found.endswith(f":{NodeKind.FILE}") else found

        imports = self._classes.imports
        outer, imports.own = imports.own, self._classes.own_imports.seen_from(user.id, inside=inside)
        try:
            found, unsure = self._classes.ways.answers(target)
            links = {node_id: MAY_RUN if unsure else 1.0 for node_id in found if node_id is not None}
            self._classes.reads = self._read.setdefault(user.file_path, set())
            head, _, name = text.rpartition(".")
            member = self._classes.module_member(self._classes.module_bound(user.file_path, head), name) if head else None
            if member is not None and member.endswith(f":{NodeKind.CONSTANT}"):
                links.setdefault(member, 1.0)
            for constant in [node_id for node_id in links if node_id.endswith(f":{NodeKind.CONSTANT}")]:
                behind, unsure = self._classes.ways.answers(functools.partial(self._classes.behind, constant))
                for cls in behind:
                    if cls is not None and cls.endswith(f":{NodeKind.CLASS}"):
                        links.setdefault(cls, MAY_RUN if unsure else links[constant])
        finally:
            self._classes.reads = None
            imports.own = outer
        return links

    def behind(self, text: str, file_path: str) -> tuple[str, str, list[SyntaxNode], bool] | None:
        """The types that a variable of the repository stands for, where a type is written with its name, with its module and its name there, and whether
        one statement sets it."""
        self._classes.reads = self._read.setdefault(file_path, set())
        try:
            return self._classes.type_behind(file_path, text)
        finally:
            self._classes.reads = None

    def wrapper(self, text: str, file_path: str) -> str | None:
        """The name that ``text`` is in Python's own language of types by the imports of the file: ``Optional`` for ``t.Optional``, and for
        ``O`` after ``from typing import Optional as O``; a builtin for itself. None: it names something else, whatever its spelling."""
        if (
            text in BUILTIN_TYPE_SKIP
            and not self._classes.import_binds(file_path, text)
            and (file_path, text) not in self._classes.same_file
        ):
            return text
        found = self._classes.typing_name(file_path, text)
        return found if found in _SAYS_NOTHING else None

    def is_cast(self, called: str | None, file_path: str) -> bool:
        """Whether ``called`` is the ``cast`` of ``typing`` by the imports of the file."""
        return called is not None and self._classes.typing_name(file_path, called) == "cast"

    def record_sources(self) -> None:
        """Add the files the resolutions read, per resolved file, to what call tracing recorded for it."""
        for path, read in self._read.items():
            self._graph.add_type_sources(path, read)

    def _dotted(self, text: str, user: Node, runs_in_order: bool) -> str | None:
        file_path = user.file_path
        self._classes.reads = self._read.setdefault(file_path, set())
        try:
            cls = self._classes.class_ref(text, file_path)
        finally:
            self._classes.reads = None
        if cls is not None:
            return cls
        root = text.split(".", 1)[0]
        bound = self.imports.get((file_path, root))
        if bound is None:  # ``P.args`` of its own ``P = ParamSpec("P")`` is nothing from outside
            return self._external(root) if self._classes.in_scope(user, root, runs_in_order=runs_in_order) is None else None
        return bound if bound.endswith(f":{NodeKind.EXTERNAL_MODULE}") else None

    def _external(self, name: str) -> str:
        node = self._externals.get(name)
        if node is None:
            node_id = f"<external>:{name}:{NodeKind.EXTERNAL_MODULE}"
            node = Node(id=node_id, name=name, kind=NodeKind.EXTERNAL_MODULE, file_path="<external>")
            self._graph.add_node(node)
            self._externals[name] = node
        return node.id
