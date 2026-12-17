"""Go dispatch considers only matching method names, in package and type order."""

from pathlib import Path
from unittest.mock import patch

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.languages.base import RepoCtx
from pipeline.languages.go import GoPlugin, TypeRef
from pipeline.symbol_table import SymbolTable


def _parse(root: Path, files: dict[str, str]) -> GoPlugin:
    (root / "go.mod").write_text("module shop\n")
    graph = KnowledgeGraph()
    for name, source in files.items():
        (root / name).write_text(source)
        graph.add_node(Node(f"{name}:{name}:File", name, NodeKind.FILE, name))
    plugin = GoPlugin()
    plugin.parse(graph, SymbolTable(), RepoCtx("shop", root))
    return plugin


def test_dispatch_preserves_type_order_and_excludes_test_and_wrong_signature_methods(tmp_path: Path) -> None:
    plugin = _parse(
        tmp_path,
        {
            "a.go": """package shop
                type Store interface { Save(int) error }
                type Wrapper struct { Store }
                type Local struct {}
                type Other struct {}
            """,
            "b.go": """package shop
                func (l Local) Save(n int) error { return nil }
                func (w Wrapper) Save(n int) error { return nil }
                func (o Other) Save(s string) error { return nil }
            """,
            "fake_test.go": "package shop\ntype Fake struct{}\nfunc (f Fake) Save(n int) error { return nil }",
            "client_test.go": "package shop_test\ntype Client struct{}\nfunc (c Client) Save(n int) error { return nil }",
        },
    )
    store = TypeRef("shop", "Store")
    expected = ["b.go:Wrapper.Save:Method", "b.go:Local.Save:Method"]
    assert plugin.dispatch_targets(store, "Save") == expected
    plugin.dispatch = "off"
    assert plugin.dispatch_targets(store, "Save") == []
    plugin.dispatch = "wrappers"
    assert plugin.dispatch_targets(store, "Save") == expected


def test_dispatch_misses_do_not_scan_packages_or_unrelated_types(tmp_path: Path) -> None:
    plugin = _parse(
        tmp_path,
        {
            "wrap.go": """package shop
                import "io"
                type Wrapper struct { io.Writer }
                type Local struct { Wrapper }
                func (l Local) Write(p []byte) (int, error) { return 0, nil }
                func (w Wrapper) Close() error { return nil }
            """,
        },
    )
    writer = TypeRef("io", "Writer")
    with patch.object(plugin, "_packages", wraps=plugin._packages) as packages:
        packages.values.side_effect = AssertionError("dispatch enumerated the package table")
        assert plugin.dispatch_targets(writer, "Write") == ["wrap.go:Local.Write:Method"]
        assert plugin.dispatch_targets(writer, "Missing") == []
