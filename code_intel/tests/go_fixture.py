"""Run the Go plug-in over a small module and read back the calls it links, in source order."""

from __future__ import annotations

import textwrap
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.languages.base import RepoCtx
from pipeline.languages.go import GoPlugin
from pipeline.symbol_table import SymbolTable


class RecordingGraph(KnowledgeGraph):
    """Keeps every link as it is added, with its line."""

    def __init__(self) -> None:
        super().__init__()
        self.added: list[Edge] = []

    def add_edge(self, edge: Edge) -> None:
        self.added.append(edge)
        super().add_edge(edge)

    def calls(self, caller: str, *, certain: bool = True) -> list[str]:
        """``file:name`` of what ``caller`` (``file:name``) calls: the certain links, or the possible ones. A call of an
        interface's method may run each method that implements it."""
        out = []
        for e in self.added:
            if e.type == EdgeType.CALLS and e.source_id.rsplit(":", 1)[0] == caller:
                if (e.confidence >= 0.7) == certain:
                    out.append(e.target_id)
                if not certain:
                    out += self.may_run(e.target_id)
        return [t.rsplit(":", 1)[0] for t in (out if certain else dict.fromkeys(out))]

    def may_run(self, method: str) -> list[str]:
        """The methods that a call of an interface's method may run: those that implement it, but not the same method of
        another place or build, which has the mark as well."""
        by = self.dispatches(method)
        fits = (e.source_id for e in self.added if e.type == EdgeType.IMPLEMENTS and e.target_id == by)
        return [each for each in fits if self.dispatches(each) is None] if by else []

    def dispatches(self, method: str) -> str | None:
        node = self.get_node(method)
        return (node.metadata or {}).get("dispatches") if node is not None else None


def link_module(root: Path, files: dict[str, str], module: str = "shop", needs: str = "") -> RecordingGraph:
    """The graph of ``files`` (path -> source) as the Go module ``module``, whose go.mod says ``needs`` as well."""
    (root / "go.mod").write_text(f"module {module}\n{needs}\n")
    graph, symtab, ctx = RecordingGraph(), SymbolTable(), RepoCtx(module, root)
    for path, source in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(textwrap.dedent(source).lstrip())
        graph.add_node(Node(f"{path}:{Path(path).name}:File", Path(path).name, NodeKind.FILE, path))
    plugin = GoPlugin()
    for phase in (plugin.parse, plugin.resolve_imports, plugin.trace_calls):
        phase(graph, symtab, ctx)
    return graph
