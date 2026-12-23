"""Go dispatch considers only matching method names, in package and type order."""

from pathlib import Path
from unittest.mock import patch

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.tests.go_fixture import link_module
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
    real = plugin._packages
    with patch.object(plugin, "_packages", wraps=real) as packages:
        packages.values.side_effect = AssertionError("dispatch enumerated the package table")
        packages.__contains__.side_effect = real.__contains__
        assert plugin.dispatch_targets(writer, "Write") == ["wrap.go:Local.Write:Method"]
        assert plugin.dispatch_targets(writer, "Missing") == []


def test_a_signature_is_compared_by_the_types_it_means(tmp_path: Path) -> None:
    files = {
        "store/store.go": """
            package store
            import web "net/http"
            type Order struct{}
            type Store interface {
                Save(o *Order, done func(id int, err error)) (map[string][]Order, error)
                Serve(w web.ResponseWriter, any interface{}, b []byte)
            }
            func use(s Store) { s.Save(nil, nil); s.Serve(nil, nil, nil) }
        """,
        "impl/impl.go": """
            package impl
            import ("net/http"; s "shop/store")
            type Mem struct{}
            func (m Mem) Save(*s.Order, func(int, error)) (map[string][]s.Order, error) { return nil, nil }
            func (m Mem) Serve(w http.ResponseWriter, v any, b []uint8) {}

            type Order struct{}
            type Other struct{} // the same words, but its own Order
            func (o Other) Save(o *Order, done func(id int, err error)) (map[string][]Order, error) { return nil, nil }
            func (o Other) Serve(w http.ResponseWriter, v any, b []uint8) {}
        """,
    }
    graph = link_module(tmp_path, files)
    assert graph.calls("store/store.go:use", certain=False) == ["impl/impl.go:Mem.Save", "impl/impl.go:Mem.Serve"]
