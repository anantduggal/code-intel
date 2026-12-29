"""Incremental TypeScript stages select files without enumerating graph nodes."""

from pathlib import Path

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.ts_files import frontend_files
from pipeline.ts_parser import parse_ts_repo


class DirectLookup(KnowledgeGraph):
    def iter_nodes(self):
        raise AssertionError("enumerated unrelated graph nodes")


def _file(path: str) -> Node:
    name = Path(path).name
    return Node(f"{path}:{name}:File", name, NodeKind.FILE, path)


def test_full_selection_preserves_walker_order_and_skips_other_mounts():
    graph = KnowledgeGraph()
    inputs = [_file("frontend/view.tsx"), _file("frontend/cart.ts")]
    for node in [*inputs, _file("cart.py"), _file("frontend/cart.py")]:
        graph.add_node(node)
    assert frontend_files(graph, None) == inputs
    assert frontend_files(graph, {"frontend/cart.py", "frontend/cart.ts"}) == inputs[1:]
    assert frontend_files(graph, set()) == []


def test_incremental_parser_skips_untouched_files_and_missing_paths(tmp_path: Path):
    graph = DirectLookup()
    for name in ("cart.ts", "tax.ts"):
        graph.add_node(_file(f"frontend/{name}"))
    (tmp_path / "cart.ts").write_text("export function cart() { return 7; }\n")
    (tmp_path / "tax.ts").write_text("export function tax() { return 3; }\n")
    changed = {"frontend/cart.ts", "frontend/removed.ts", "backend.py"}
    parse_ts_repo(graph, tmp_path, changed_files=changed)
    assert graph.get_node("frontend/cart.ts:cart:Function") is not None
    assert graph.get_node("frontend/tax.ts:tax:Function") is None


def test_an_update_links_only_the_imports_of_the_changed_files(tmp_path: Path):
    from code_intel.constants import EdgeType
    from pipeline.symbol_table import SymbolTable
    from pipeline.ts_import_resolver import resolve_ts_imports

    graph = KnowledgeGraph()
    for name in ("cart.ts", "tax.ts", "unrelated.ts"):
        node = _file(f"frontend/{name}")
        node.metadata = {"imports": [{"source": "./tax"}]}
        graph.add_node(node)
    resolve_ts_imports(graph, SymbolTable(), tmp_path, changed_files={"frontend/cart.ts"})
    edges = graph.get_edges(EdgeType.IMPORTS)
    assert [(edge.source_id, edge.target_id) for edge in edges] == [("frontend/cart.ts:cart.ts:File", "frontend/tax.ts:tax.ts:File")]
