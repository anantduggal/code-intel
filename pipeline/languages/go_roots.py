"""Dead-code roots for Go: what is alive although nothing in the module calls or names it.

- `main` of a command and every `init`;
- the public API: an exported function or type of a package another module can import (not `main`, not below
  `internal/`);
- a function cgo exports (`//export`) or the linker binds (`//go:linkname`).

The declarations of one name for different builds are alive together: a build uses one of them.

A type keeps its exported methods alive: an interface of another module (`fmt.Stringer`, `http.Handler`) may ask for
them, and those interfaces cannot be seen here. A method keeps its type alive. Uses that are not calls are recorded on
their user by the call tracer (`dead_code_refs`), so what only dead code uses is dead too. Test files are alive as a whole, as
in every language.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import TYPE_CHECKING

from code_intel.constants import NodeKind
from pipeline.languages.base import uses_are_resolved
from pipeline.source import read_source_text

if TYPE_CHECKING:
    from pipeline.languages.go import GoFile, GoPackage

_BOUND = re.compile(r"^//(?:export|go:linkname) (\w+)", re.M)


def mark_roots(graph, files: Iterable[GoFile], packages: dict[str, GoPackage], declared_twice: Iterable[tuple[str, ...]]) -> None:
    by_path = {gf.path: gf for gf in files}
    bound: dict[str, frozenset[str]] = {}
    for node in graph.iter_nodes():
        gf = by_path.get(node.file_path)
        if gf is None or node.kind in (NodeKind.FILE, NodeKind.METHOD):
            continue
        if node.kind == NodeKind.FUNCTION and gf.path not in bound:
            bound[gf.path] = frozenset(_BOUND.findall(read_source_text(gf.abs_path, encoding="utf-8", errors="replace")))
        reason = _reason(node, gf, bound.get(gf.path, frozenset()))
        if reason is not None:
            node.metadata["dead_code_root"] = reason
    uses_are_resolved(graph, by_path)
    for nodes in declared_twice:
        for a, b in ((nodes[0], other) for other in nodes[1:]):
            graph.get_node(a).metadata.setdefault("dead_code_refs", []).append(b)
            graph.get_node(b).metadata.setdefault("dead_code_refs", []).append(a)
    for pkg in packages.values():
        for info in pkg.types.values():
            owner = graph.get_node(info.node_id) if info.node_id else None
            if owner is None or info.kind == NodeKind.INTERFACE:
                continue
            exported = [m for name, m in info.methods.items() if name[:1].isupper()]
            if exported:
                owner.metadata.setdefault("dead_code_refs", []).extend(exported)
            for method in info.methods.values():
                graph.get_node(method).metadata.setdefault("dead_code_refs", []).append(info.node_id)


def _reason(node, gf: GoFile, bound: frozenset[str]) -> str | None:
    name, package = node.name, gf.package
    if node.kind == NodeKind.FUNCTION:
        if name == "init" or (name == "main" and package.name == "main"):
            return f"alive_entry: Go runs {name}"
        if name in bound:
            return "alive_exported: bound by cgo or the linker"
    importable = package.name != "main" and "internal" not in package.import_path.split("/")
    if importable and name[:1].isupper():
        return "alive_public_api: another module can import it"
    return None
