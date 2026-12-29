"""Go interfaces: their methods are symbols, a call through one links to it, and implementers point back at it."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.tests.go_fixture import RecordingGraph, link_module

pytest.importorskip("tree_sitter_go")

from pipeline.languages.go_handover import ReturnPaths
from pipeline.languages.grammars import syntax_tree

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


def test_an_interface_assertion_keeps_the_factory_receivers_that_can_pass(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "writer.go": """
            package shop
            import "net/http"

            type writer interface { Kind() int }
            type plain struct{}
            func (*plain) Kind() int { return 0 }
            type one struct{ plain }
            func (*one) Flush() {}
            type two struct{ plain }
            func (*two) Flush() {}
            type three struct{ plain }
            func (*three) Flush() {}
            type four struct{ plain }
            func (*four) Flush() {}
            type other struct{ plain }
            func (*other) Flush() {}

            func run(f func()) { f() }
            func table() {
                for _, row := range []struct { wrap func() writer }{
                    {func() writer { return &one{} }},
                    {func() writer { return &two{} }},
                    {func() writer { return &three{} }},
                    {func() writer { return &four{} }},
                } {
                    run(func() { run(func() { row.wrap().(http.Flusher).Flush() }) })
                }
            }

            func makeWriter(flag bool) writer {
                if flag { return &one{} }
                return &plain{}
            }
            func named(flag bool) {
                w := makeWriter(flag)
                if f, ok := w.(http.Flusher); ok { f.Flush() }
            }
            func direct(w *one) { w.Flush() }
            func outside(w writer) { w.(http.Flusher).Flush() }
        """
        },
    )

    def flushed(function: str) -> dict[str, float]:
        return {
            edge.target_id: edge.confidence
            for edge in graph.added
            if edge.type == EdgeType.CALLS
            and edge.source_id == f"writer.go:{function}:Function"
            and edge.target_id.startswith("writer.go:")
            and edge.target_id.endswith(".Flush:Method")
        }

    assert flushed("direct") == {"writer.go:one.Flush:Method": 0.8}
    assert flushed("outside") == {}
    assert set(flushed("table")) == {f"writer.go:{name}.Flush:Method" for name in ("one", "two", "three", "four")}
    assert all(confidence < 0.8 for confidence in flushed("table").values())
    assert set(flushed("named")) == {"writer.go:one.Flush:Method"}


def test_a_mutated_or_escaped_factory_result_keeps_only_the_contract(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "writer.go": """
            package shop

            type flusher interface { Flush() }
            type writer interface { Kind() int }
            type concrete struct{}
            func (*concrete) Kind() int { return 0 }
            func (*concrete) Flush() {}
            func makeWriter() writer { return &concrete{} }

            func reassigned(external writer) {
                w := makeWriter()
                w = external
                w.(flusher).Flush()
            }

            func usedBeforeWrite(external writer) {
                w := makeWriter()
                w.(flusher).Flush()
                w = external
            }

            func capturedBeforeWrite(external writer) {
                w := makeWriter()
                later := func() { w.(flusher).Flush() }
                w = external
                later()
            }

            func escaped(replace func(*writer)) {
                w := makeWriter()
                replace(&w)
                w.(flusher).Flush()
            }

            type row struct { wrap func() writer }
            type replacement struct{}
            func (*replacement) Kind() int { return 0 }
            func (*replacement) Flush() {}
            func overwrite(r *row) {
                r.wrap = func() writer { return &replacement{} }
            }
            func tableEscaped() {
                for _, item := range []row{{func() writer { return &concrete{} }}} {
                    overwrite(&item)
                    item.wrap().(flusher).Flush()
                }
            }

            func tableChanged(replace func() writer) {
                for _, row := range []struct { wrap func() writer }{
                    {func() writer { return &concrete{} }},
                } {
                    row.wrap = replace
                    row.wrap().(flusher).Flush()
                }
            }
        """
        },
    )
    for caller in ("reassigned", "escaped", "tableChanged", "tableEscaped", "capturedBeforeWrite"):
        calls = {edge.target_id for edge in graph.added if edge.type == EdgeType.CALLS and edge.source_id == f"writer.go:{caller}:Function"}
        assert "writer.go:flusher.Flush:Method" in calls
        assert "writer.go:concrete.Flush:Method" not in calls
    assert any(
        edge.source_id == "writer.go:usedBeforeWrite:Function"
        and edge.target_id == "writer.go:concrete.Flush:Method"
        and edge.type == EdgeType.CALLS
        for edge in graph.added
    )


def test_a_foreign_private_method_cannot_pass_the_factory_assertion(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "foreign/value.go": """
                package foreign
                type Value struct{}
                func (*Value) hidden() {}
                func (*Value) Flush() {}
            """,
            "writer.go": """
                package shop
                import "shop/foreign"

                type writer interface { Kind() int }
                type flusher interface { Flush(); hidden() }
                type concrete struct{ foreign.Value }
                func (*concrete) Kind() int { return 0 }
                func makeWriter() writer { return &concrete{} }
                func use() { makeWriter().(flusher).Flush() }
            """,
        },
    )
    calls = {edge.target_id for edge in graph.added if edge.type == EdgeType.CALLS and edge.source_id == "writer.go:use:Function"}
    assert "writer.go:flusher.Flush:Method" in calls
    assert "foreign/value.go:Value.Flush:Method" not in calls


def test_factory_assertions_only_follow_reachable_returns(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "writer.go": """
                package shop
                type writer interface { Kind() int }
                type flusher interface { Flush() }
                type first struct{}
                func (*first) Kind() int { return 0 }
                func (*first) Flush() {}
                type second struct{}
                func (*second) Kind() int { return 0 }
                func (*second) Flush() {}
                type unreachable struct{}
                func (*unreachable) Kind() int { return 0 }
                func (*unreachable) Flush() {}

                func straight() writer {
                    return &first{}
                    return &unreachable{}
                }
                func branches(flag bool) writer {
                    if flag { return &first{} } else { return &second{} }
                    return &unreachable{}
                }
                func withJump(flag bool) writer {
                    if flag { goto alternate }
                    return &first{}
                alternate:
                    return &second{}
                    return &unreachable{}
                }
                func useStraight() { straight().(flusher).Flush() }
                func useBranches(flag bool) { branches(flag).(flusher).Flush() }
                func useJump(flag bool) { withJump(flag).(flusher).Flush() }
            """,
        },
    )
    for caller, receivers in (("useStraight", ["first"]), ("useBranches", ["first", "second"]), ("useJump", ["first", "second"])):
        calls = {
            edge.target_id
            for edge in graph.added
            if edge.type == EdgeType.CALLS and edge.source_id == f"writer.go:{caller}:Function" and edge.target_id.endswith(".Flush:Method")
        }
        assert calls == {"writer.go:flusher.Flush:Method", *(f"writer.go:{receiver}.Flush:Method" for receiver in receivers)}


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


@pytest.mark.parametrize("separator", ["\n", " else "], ids=["siblings", "nested"])
def test_factory_reachability_visits_linear_number_of_places(separator: str) -> None:
    class CountingPaths(ReturnPaths):
        steps = 0

        def _entry(self, node):
            self.steps += 1
            return super()._entry(node)

    def steps(size: int) -> int:
        branches = separator.join(f"if n == {i} {{ return n }}" for i in range(size))
        source = f"package p\nfunc makeValue(n int) int {{\n{branches}\nreturn 0\n}}".encode()
        tree = syntax_tree("p.go", source)
        assert tree is not None and not tree.root_node.has_error
        function = tree.root_node.named_children[-1]
        paths = CountingPaths(function, source)
        pending = [function]
        returns = 0
        while pending:
            node = pending.pop()
            if node.type == "return_statement":
                assert paths.can_reach(node)
                returns += 1
            pending.extend(reversed(node.named_children))
        assert returns == size + 1
        return paths.steps

    small, large = steps(64), steps(128)
    assert 0 < large <= 2 * small + 4
