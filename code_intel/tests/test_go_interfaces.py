"""Go interfaces: their methods are symbols, a call through one links to it, and implementers point back at it."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.tests.go_fixture import RecordingGraph, link_module

pytest.importorskip("tree_sitter_go")

FILES = {
    "store/store.go": """
        package store

        import "io"

        type Closer interface{ Close() error }

        // Store keeps orders.
        type Store interface {
            Closer
            io.Reader
            // Save writes one.
            Save(id int) error
            Next() Store
        }

        type Number interface{ ~int | ~string }

        // Render has a method of its own name.
        type Render interface{ Render() }

        var Default Store
    """,
    "mem/mem.go": """
        package mem

        import "shop/store"

        type Mem struct{}
        func (m *Mem) Close() error { return nil }
        func (m *Mem) Read(p []byte) (int, error) { return 0, nil }
        func (m *Mem) Save(id int) error { return nil }
        func (m *Mem) Next() store.Store { return m }

        type Half struct{} // no Close
        func (h Half) Save(id int) error { return nil }
        func (h Half) Next() store.Store { return nil }

        type Logged struct{ store.Store }
        func (l Logged) Save(id int) error { return l.Store.Save(id) }
    """,
    "use.go": """
        package shop

        import (
            "shop/mem"
            "shop/store"
        )

        func use(s store.Store, l mem.Logged, r store.Render) {
            s.Save(1)
            s.Close()
            s.Next().Save(2)
            store.Default.Save(3)
            l.Close()
            l.Save(4)
            r.Render()
        }
    """,
}
STORE, MEM = "store/store.go:", "mem/mem.go:"


@pytest.fixture(scope="module")
def graph(tmp_path_factory: pytest.TempPathFactory) -> RecordingGraph:
    return link_module(tmp_path_factory.mktemp("go"), FILES)


def test_an_interface_method_is_a_symbol_of_its_interface(graph: RecordingGraph) -> None:
    save = graph.get_node(STORE + "Store.Save:Method")
    assert save is not None
    assert (save.name, save.kind, save.qualified_name, save.parameters) == ("Save", NodeKind.METHOD, "shop/store:Store.Save", "(id int)")
    assert (save.start_line, save.end_line) == (12, 12)
    assert (save.metadata or {})["dead_code_roots"] is False  # a declaration has no body to be dead
    defined = {e.target_id for e in graph.added if e.type == EdgeType.DEFINES and e.source_id == STORE + "Store:Interface"}
    assert defined == {STORE + "Store.Save:Method", STORE + "Store.Next:Method"}  # embedded ones belong to their own


def test_a_call_through_an_interface_links_to_its_method(graph: RecordingGraph) -> None:
    assert graph.calls("use.go:use") == [
        STORE + "Store.Save",
        STORE + "Closer.Close",  # from an embedded interface
        STORE + "Store.Save",  # on the result of an interface method
        STORE + "Store.Next",
        STORE + "Store.Save",  # on a package variable
        STORE + "Closer.Close",  # through a struct that embeds the interface
        MEM + "Logged.Save",
        STORE + "Render.Render",
    ]


def test_the_implementers_stay_possible_targets(graph: RecordingGraph) -> None:
    assert set(graph.calls("use.go:use", certain=False)) == {MEM + "Mem.Save", MEM + "Mem.Next", MEM + "Mem.Close", MEM + "Logged.Save"}


def test_an_implementers_method_points_at_the_interfaces(graph: RecordingGraph) -> None:
    links = {(e.source_id, e.target_id): e.confidence for e in graph.added if e.type == EdgeType.IMPLEMENTS}
    assert links == {
        (MEM + "Mem:Class", STORE + "Store:Interface"): 0.5,
        (MEM + "Mem:Class", STORE + "Closer:Interface"): 0.5,
        (MEM + "Logged:Class", STORE + "Store:Interface"): 0.5,
        (MEM + "Mem.Save:Method", STORE + "Store.Save:Method"): 0.5,
        (MEM + "Mem.Next:Method", STORE + "Store.Next:Method"): 0.5,
        (MEM + "Mem.Close:Method", STORE + "Closer.Close:Method"): 0.5,
        (MEM + "Logged.Save:Method", STORE + "Store.Save:Method"): 0.5,
    }


def test_a_test_files_fake_implements_the_interface(tmp_path: Path) -> None:
    files = {
        "a.go": "package shop\ntype Store interface{ Save() }\n",
        "a_test.go": "package shop\ntype fake struct{}\nfunc (f fake) Save() {}\n",
    }
    links = {(e.source_id, e.target_id) for e in link_module(tmp_path, files).added if e.type == EdgeType.IMPLEMENTS}
    assert ("a_test.go:fake.Save:Method", "a.go:Store.Save:Method") in links


def test_both_build_twins_of_an_interface_have_their_methods(tmp_path: Path) -> None:
    twin = "//go:build %s\n\npackage shop\ntype Store interface{ Save() }\n"
    graph = link_module(tmp_path, {"a.go": twin % "fast", "b.go": twin % "!fast", "c.go": "package shop\nfunc use(s Store) { s.Save() }\n"})
    assert graph.calls("c.go:use") == ["b.go:Store.Save"]
    assert {e.target_id for e in graph.added if e.type == EdgeType.DEFINES and "Store:" in e.source_id} == {
        "a.go:Store.Save:Method",
        "b.go:Store.Save:Method",
    }


EMBEDDING = """
    package app
    type Store interface { Load(); Save() }
    type base struct{}
    func (base) Load() {}
    type middle struct{ base }
    type Full struct{ *middle }
    func (Full) Save() {}
    type Own struct{ base }
    func (Own) Load() {}
    func (Own) Save() {}
    type Half struct{ base }
    func use(s Store) { s.Load() }
    func plain(s interface{ Load(); Save() }) { s.Load() }
"""


def test_a_type_may_satisfy_an_interface_with_a_method_it_embeds(tmp_path: Path) -> None:
    graph = link_module(tmp_path, {"a.go": EMBEDDING})
    assert graph.calls("a.go:use") == ["a.go:Store.Load"]
    assert graph.calls("a.go:use", certain=False) == ["a.go:Own.Load", "a.go:base.Load"]
    assert sorted(graph.calls("a.go:plain", certain=False)) == ["a.go:Own.Load", "a.go:base.Load"]  # an interface written in place
    implements = {(e.source_id.rsplit(":", 1)[0], e.target_id.rsplit(":", 1)[0]) for e in graph.added if e.type == EdgeType.IMPLEMENTS}
    implements = {(method, of) for method, of in implements if of.startswith("a.go:Store")}
    assert implements == {
        ("a.go:Full", "a.go:Store"),
        ("a.go:Own", "a.go:Store"),
        ("a.go:base.Load", "a.go:Store.Load"),
        ("a.go:Full.Save", "a.go:Store.Save"),
        ("a.go:Own.Load", "a.go:Store.Load"),
        ("a.go:Own.Save", "a.go:Store.Save"),
    }
