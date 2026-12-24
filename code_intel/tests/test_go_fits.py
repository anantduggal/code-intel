"""Go: which types have the methods an interface asks for (Go spec, "Method sets", "Uniqueness of identifiers")."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.go_fixture import RecordingGraph, link_module
from pipeline.dead_code import detect_dead_code

pytest.importorskip("tree_sitter_go")


def _fits(graph: RecordingGraph, interface_method: str) -> list[str]:
    return sorted(
        e.source_id.rsplit(":", 1)[0] for e in graph.added if e.type == EdgeType.IMPLEMENTS and e.target_id.startswith(interface_method)
    )


@pytest.mark.parametrize(
    "asked", ["type stopper interface{ stop() }\nfunc use(s stopper) { s.stop() }", "func use(s interface{ stop() }) { s.stop() }"]
)
def test_an_unexported_method_belongs_to_its_package(tmp_path: Path, asked: str) -> None:
    other = "type t struct{}\nfunc (t) stop() {}\n"
    files = {
        "a/a.go": f"package a\n{asked}\n{other}",
        "b/b.go": f"package b\n{asked}\n{other}",
        "c/c.go": 'package c\nimport "shop/a"\ntype t struct{ a.T }\n',
        "a/t.go": "package a\ntype T struct{}\nfunc (T) stop() {}\n",
    }
    graph = link_module(tmp_path, files)
    assert sorted(graph.calls("a/a.go:use", certain=False)) == ["a/a.go:t.stop", "a/t.go:T.stop"]
    assert graph.calls("b/b.go:use", certain=False) == ["b/b.go:t.stop"]


@pytest.mark.parametrize(
    "asked",
    [
        "type asked interface{ stop(); name() string }\nfunc use(x any) { x.(asked).stop() }",
        "func use(x any) { x.(interface{ stop(); name() string }).stop() }",
        "func use(x any) bool { _, ok := x.(interface{ stop(); name() string }); return ok }",
    ],
)
def test_each_method_that_an_assertion_asks_for_is_used(tmp_path: Path, asked: str) -> None:
    code = f'package main\n{asked}\ntype t struct{{}}\nfunc (t) stop() {{}}\nfunc (t) name() string {{ return "" }}\nfunc (t) more() {{}}\nfunc main() {{ use(t{{}}) }}\n'
    graph = link_module(tmp_path, {"a.go": code})
    detect_dead_code(graph, tmp_path)
    dead = {n.id for n in graph.iter_nodes() if (n.metadata or {}).get("dead_status") in ("dead", "suspected")}
    assert dead == {"a.go:t.more:Method"}


GENERIC = {
    "a generic type for one of its instances": (
        "type asked interface{ put(int) }",
        "type box[T any] struct{}\nfunc (box[T]) put(v T) {}",
        True,
    ),
    "with two that agree": (
        "type asked interface{ put(int, []int) }",
        "type box[T any] struct{}\nfunc (box[E]) put(v E, more []E) {}",
        True,
    ),
    "with two that do not": (
        "type asked interface{ put(int, []string) }",
        "type box[T any] struct{}\nfunc (box[T]) put(v T, more []T) {}",
        False,
    ),
    "over two methods": (
        "type asked interface{ put(int); get() string }",
        "type box[T any] struct{}\nfunc (box[T]) put(v T) {}\nfunc (box[T]) get() (v T) { return }",
        False,
    ),
    "a type for an instance of a generic interface": (
        "type asked[K comparable] interface{ put(map[K]bool) }",
        "type box struct{}\nfunc (box) put(map[string]bool) {}",
        True,
    ),
    "embedded with an argument": (
        "type graph[N any] interface{ put(N) }\ntype asked interface{ graph[int] }",
        "type box struct{}\nfunc (box) put(int) {}",
        True,
    ),
    "both generic": (
        "type asked[K any] interface{ put(K, func(K) error) }",
        "type box[T any] struct{}\nfunc (box[T]) put(T, func(T) error) {}",
        True,
    ),
    "another shape": ("type asked[K any] interface{ put([]K) }", "type box[T any] struct{}\nfunc (box[T]) put(map[string]T) {}", False),
    "an alias of a basic type": ("type asked interface{ put(int) }", "type num = int\ntype box struct{}\nfunc (box) put(num) {}", True),
    "an alias of a type without a name": (
        "type asked interface{ put([]int) }",
        "type nums = []int\ntype box struct{}\nfunc (box) put(nums) {}",
        True,
    ),
}


@pytest.mark.parametrize("name", GENERIC)
def test_signatures_with_type_parameters_and_aliases(tmp_path: Path, name: str) -> None:
    asked, given, fits = GENERIC[name]
    graph = link_module(tmp_path, {"a.go": f"package app\n{asked}\n{given}\n"})
    put = "a.go:graph.put" if "graph" in asked else "a.go:asked.put"
    assert _fits(graph, put) == (["a.go:box.put"] if fits else [])


@pytest.mark.parametrize(
    "asked",
    [
        "type asked interface{ io.Writer; Reset() }\nfunc use(x asked) { x.Reset() }",
        "func use(x interface{ io.Writer; Reset() }) { x.Reset() }",
    ],
)
def test_what_an_interface_embeds_from_the_standard_library_is_asked_for(tmp_path: Path, asked: str) -> None:
    code = f"""package app
import "io"
{asked}
type both struct{{}}
func (both) Reset() {{}}
func (both) Write(b []byte) (int, error) {{ return 0, nil }}
type one struct{{}}
func (one) Reset() {{}}
type wraps struct{{ io.Writer }}
func (wraps) Reset() {{}}
type reads struct{{ io.Reader }}
func (reads) Reset() {{}}
"""
    graph = link_module(tmp_path, {"a.go": code})
    assert sorted(graph.calls("a.go:use", certain=False)) == ["a.go:both.Reset", "a.go:wraps.Reset"]


@pytest.mark.parametrize(
    "brings, fits",
    [
        ('"io"\ntype box struct{ io.Closer }', True),
        ('"io"\ntype box struct{ io.Reader }', False),
        ('"example.com/x"\ntype box struct{ *x.Conn }', True),
        ('"time"\ntype box struct{ *time.Timer }', False),
    ],
)
def test_what_a_type_embeds_from_outside_counts(tmp_path: Path, brings: str, fits: bool) -> None:
    code = f"package app\nimport {brings}\nfunc (box) send() {{}}\ntype asked interface{{ send(); Close() error }}\n"
    assert _fits(link_module(tmp_path, {"a.go": code}), "a.go:asked.send") == (["a.go:box.send"] if fits else [])


def test_no_type_from_outside_brings_an_unexported_method(tmp_path: Path) -> None:
    code = (
        'package app\nimport "example.com/x"\ntype box struct{ x.Conn }\nfunc (box) Send() {}\ntype asked interface{ Send(); sealed() }\n'
    )
    assert _fits(link_module(tmp_path, {"a.go": code}), "a.go:asked.Send") == []


@pytest.mark.parametrize(
    "code",
    [
        "type box[T interface{ Stop() }] struct{ v T }\nfunc (b box[T]) use() { b.v.Stop() }",
        "func use(x interface{ interface{ Stop() } }) { x.Stop() }",
        "type asked interface{ interface{ Stop() } }\nfunc use(x asked) { x.Stop() }",
    ],
)
def test_an_interface_in_place_wherever_it_stands(tmp_path: Path, code: str) -> None:
    graph = link_module(tmp_path, {"a.go": f"package app\ntype t struct{{}}\nfunc (t) Stop() {{}}\n{code}\n"})
    user = next(n.id for n in graph.iter_nodes() if n.id.split(":")[1] in ("use", "box.use"))
    links = [
        e.target_id
        for e in graph.added
        if e.source_id == user and e.type in (EdgeType.CALLS, EdgeType.REFERENCES) and ":interface#" in e.target_id
    ]
    assert links and all(graph.may_run(m) == ["a.go:t.Stop:Method"] for m in links)


#: What a type embeds, what the interface embeds, and whether the type has all it asks for besides `Tag()`.
FROM_THE_LIBRARY = {
    "a connection": ("*net.TCPConn", "net.Conn", True),
    "a buffer": ("bytes.Buffer", "io.ReadWriter", True),
    "a buffer that cannot close": ("bytes.Buffer", "io.Closer", False),
    "a file": ("*os.File", "io.ReadCloser", True),
    "a function type": ("http.HandlerFunc", "http.Handler", True),
    "a list type": ("sort.IntSlice", "sort.Interface", True),
    "two readers in one": ("bufio.ReadWriter", "io.ReadWriter", True),
    "a lock": ("sync.Mutex", "sync.Locker", True),
    "an interface with a method of its own package": ("testing.TB", "testing.TB", True),
    "a type with that method": ("*testing.T", "testing.TB", True),
    "a type without it": ("*log.Logger", "testing.TB", False),
}


@pytest.mark.parametrize("name", FROM_THE_LIBRARY)
def test_what_an_embedded_type_of_the_standard_library_brings(tmp_path: Path, name: str) -> None:
    embedded, asked, fits = FROM_THE_LIBRARY[name]
    code = f"""
        package app
        import ("bufio"; "bytes"; "io"; "log"; "net"; "net/http"; "os"; "sort"; "sync"; "testing")
        type box struct{{ {embedded} }}
        func (*box) Tag() {{}}
        type asked interface{{ {asked}; Tag() }}
        var _ = []any{{bufio.NewReader, bytes.NewReader, io.EOF, log.New, net.Dial, http.Get, os.Open, sort.Ints, sync.OnceFunc, testing.Short}}
    """
    assert _fits(link_module(tmp_path, {"a.go": code}), "a.go:asked.Tag") == (["a.go:box.Tag"] if fits else [])


#: Two ways to write the types of a method, what they need, and whether they are one type (Go spec, "Type identity").
SPELLINGS = {
    "an alias of the standard library": ("os.FileInfo", "fs.FileInfo", True),
    "the same in a list": ("[]os.DirEntry", "[]fs.DirEntry", True),
    "a hexadecimal length": ("[0x10]byte", "[16]byte", True),
    "another length": ("[15]byte", "[16]byte", False),
    "a constant as length": ("[size]byte", "[16]byte", True),
    "a constant as length and a list": ("[size]byte", "[]byte", False),
    "a variadic parameter and a list": ("...int", "[]int", False),
    "a pointer embedded in a struct": ("struct{ *One }", "struct{ One }", False),
    "a name for what the other embeds": ("struct{ One One }", "struct{ One }", False),
    "an alias embedded, which is the field's name": ("struct{ Same }", "struct{ One }", False),
    "a field after an unknown one": ("struct{ a interface{ fs.File }; b int }", "struct{ a interface{ fs.File }; b string }", False),
    "a field called like an alias": ("struct{ same One }", "struct{ same same }", True),
    "a field called like a generic alias": ("struct{ list []int }", "struct{ list list[int] }", True),
    "an empty tag": ("struct{ A int `` }", "struct{ A int }", True),
    "a generic alias that drops its argument": ("num[string]", "int", True),
    "one result in brackets": ("func() (int)", "func() int", True),
    "named results": ("func(x int) (n int, err error)", "func(int) (int, error)", True),
    "another result": ("func() string", "func() int", False),
    "brackets": ("(int)", "int", True),
    "a channel in brackets": ("chan<- (chan int)", "chan<- chan int", True),
    "the arrow of another channel": ("chan (<-chan int)", "chan<- chan int", False),
    "three channels": ("chan<- (chan<- (chan int))", "chan<- chan<- chan int", True),
    "grouped fields": ("struct{ x, y int }", "struct{ x int; y int }", True),
    "another field": ("struct{ x int }", "struct{ z int }", False),
    "two ways to quote a tag": ('struct{ n int `json:"n"` }', 'struct{ n int "json:\\"n\\"" }', True),
    "another tag": ('struct{ n int `json:"n"` }', "struct{ n int }", False),
    "methods in another order": ("interface{ One(); Two() }", "interface{ Two(); One() }", True),
    "an interface that embeds one": ("interface{ one }", "interface{ One() }", True),
    "any behind a pointer": ("*any", "*interface{}", True),
    "a generic alias": ("list[int]", "[]int", True),
    "a generic alias of another type": ("list[int]", "[]string", False),
    "a generic alias in one": ("list[list[int]]", "[][]int", True),
}


@pytest.mark.parametrize("name", SPELLINGS)
def test_a_signature_is_compared_by_the_types_it_means(tmp_path: Path, name: str) -> None:
    asked, given, fits = SPELLINGS[name]
    code = f"""
        package app
        import ("io/fs"; "os")
        const size = 16
        type one interface{{ One() }}
        type One struct{{}}
        type Same = One
        type same = One
        type num[T any] = int
        type list[T any] = []T
        type asked interface{{ put(v {asked}) }}
        type box struct{{}}
        func (box) put(v {given}) {{}}
        var _, _ = os.Open, fs.ValidPath
    """
    assert _fits(link_module(tmp_path, {"a.go": code}), "a.go:asked.put") == (["a.go:box.put"] if fits else [])


@pytest.mark.parametrize("asked, fits", [("int", True), ("string", False)])
@pytest.mark.parametrize(
    "given",
    [
        "type box struct{}\nfunc (box) get() (v int) { return }",
        "type base[P any] struct{}\nfunc (base[P]) get() (v P) { return }\ntype box struct{ base[int] }",
        "type base[P any] struct{}\nfunc (base[P]) get() (v P) { return }\ntype more[Q any] struct{ base[Q] }\ntype box struct{ more[int] }",
    ],
)
def test_a_type_argument_counts(tmp_path: Path, given: str, asked: str, fits: bool) -> None:
    code = f"package app\ntype getter[P any] interface{{ get() P }}\ntype again[P any] interface{{ getter[P] }}\ntype asked interface{{ again[{asked}]; tag() }}\n{given}\nfunc (box) tag() {{}}\n"
    assert _fits(link_module(tmp_path, {"a.go": code}), "a.go:asked.tag") == (["a.go:box.tag"] if fits else [])


@pytest.mark.parametrize("result, fits", [("error", True), ("", False)])
def test_what_is_brought_has_its_signature(tmp_path: Path, result: str, fits: bool) -> None:
    code = f'package app\nimport "io"\ntype box struct{{ io.Closer }}\nfunc (box) tag() {{}}\ntype asked interface{{ tag(); Close() {result} }}\n'
    assert _fits(link_module(tmp_path, {"a.go": code}), "a.go:asked.tag") == (["a.go:box.tag"] if fits else [])


def test_an_interface_that_only_embeds_others_from_outside(tmp_path: Path) -> None:
    code = """
        package app
        import "io"
        type asked interface{ io.Reader; io.Closer }
        type both struct{}
        func (both) Read([]byte) (int, error) { return 0, nil }
        func (both) Close() error { return nil }
        type one struct{}
        func (one) Close() error { return nil }
        func use(x asked) { x.Close() }
    """
    graph = link_module(tmp_path, {"a.go": code})
    assert _fits(graph, "a.go:asked:Interface") == ["a.go:both"]
    assert graph.calls("a.go:use", certain=False) == ["a.go:both.Close"]


@pytest.mark.parametrize("named", ["type asked io.Closer", "type first interface{ io.Closer }\ntype asked first"])
def test_a_type_declared_as_an_interface_asks_for_its_methods(tmp_path: Path, named: str) -> None:
    code = f'package app\nimport "io"\n{named}\ntype box struct{{}}\nfunc (box) Close() error {{ return nil }}\nfunc use(x asked) {{ x.Close() }}\n'
    assert link_module(tmp_path, {"a.go": code}).calls("a.go:use", certain=False) == ["a.go:box.Close"]


#: What a method of `box[T]` takes, and what the interface asks for.
WITH_A_PARAMETER = {
    "the last field": ("struct{ v T }", "struct{ v int }", True),
    "the first of two fields": ("struct{ v T; w string }", "struct{ v int; w string }", True),
    "the first of two, the other differs": ("struct{ v T; w string }", "struct{ v int; w bool }", False),
    "a field with a tag": ("struct{ v T `a` }", "struct{ v int `a` }", True),
    "another tag": ("struct{ v T `a` }", "struct{ v int `b` }", False),
    "a method of an interface": ("interface{ get() T; set(T) }", "interface{ set(int); get() int }", True),
    "two different types": ("struct{ v T; w T }", "struct{ v int; w string }", False),
    "a variadic parameter": ("T", "...int", False),
    "a function with a variadic parameter": ("T", "func(...int)", True),
}


@pytest.mark.parametrize("name", WITH_A_PARAMETER)
def test_a_type_parameter_inside_a_type(tmp_path: Path, name: str) -> None:
    given, asked, fits = WITH_A_PARAMETER[name]
    code = f"package app\ntype asked interface{{ put({asked}) }}\ntype box[T any] struct{{}}\nfunc (box[T]) put({given}) {{}}\n"
    assert _fits(link_module(tmp_path, {"a.go": code}), "a.go:asked.put") == (["a.go:box.put"] if fits else [])


#: The declarations of a type `box` with a method `own`, and whether it has `Stop() string` as well.
HAS_STOP = {
    "a type made from one with a method": ("type base int\nfunc (base) Stop() string { return s }\ntype box base", False),
    "a type made from one of the library": ("type box time.Duration", False),
    "an alias of one with a method": (
        "type base int\nfunc (base) Stop() string { return s }\ntype box struct{ same }\ntype same = base",
        True,
    ),
    "a type made from an interface, embedded": ("type base interface{ Stop() string }\ntype again base\ntype box struct{ again }", True),
    "two embedded types that both have it": (
        "type a struct{}\nfunc (a) Stop() string { return s }\ntype b struct{}\nfunc (b) Stop() string { return s }\ntype box struct{ a; b }",
        False,
    ),
    "one of them deeper": (
        "type a struct{}\nfunc (a) Stop() string { return s }\ntype b struct{ c }\ntype c struct{}\nfunc (c) Stop() string { return s }\ntype box struct{ a; b }",
        True,
    ),
    "one type by two ways": (
        "type a struct{}\nfunc (a) Stop() string { return s }\ntype b struct{ a }\ntype c struct{ a }\ntype box struct{ b; c }",
        False,
    ),
    "an interface of two that both ask for it": (
        "type a interface{ Stop() string }\ntype b interface{ a; Stop() string }\ntype box struct{ b }",
        True,
    ),
    "an interface in an interface, beside a deeper type": (
        "type a interface{ Stop() string }\ntype b interface{ a; More() }\ntype c struct{}\nfunc (c) Stop() string { return s }\ntype d struct{ c }\ntype box struct{ b; d }",
        True,
    ),
    "one type by two ways that join again": (
        "type a struct{}\nfunc (a) Stop() string { return s }\ntype m struct{ a }\ntype b struct{ m }\ntype c struct{ m }\ntype box struct{ b; c }",
        False,
    ),
    "two interfaces that both ask for it": (
        "type a interface{ Stop() string }\ntype b interface{ Stop() string }\ntype box struct{ a; b }",
        False,
    ),
    "a field that hides it": ("type a struct{}\nfunc (a) Stop() string { return s }\ntype box struct{ a; Stop int }", False),
}


@pytest.mark.parametrize("name", HAS_STOP)
def test_the_methods_that_a_type_has(tmp_path: Path, name: str) -> None:
    declared, has = HAS_STOP[name]
    asked = "String" if "Duration" in declared else "Stop"
    code = f'package app\nimport "time"\nconst s = ""\nvar _ = time.Now\n{declared}\nfunc (box) own() {{}}\ntype asked interface{{ own(); {asked}() string }}\n'
    assert _fits(link_module(tmp_path, {"a.go": code}), "a.go:asked.own") == (["a.go:box.own"] if has else [])


def test_an_embedded_error_is_a_field_that_hides_its_method(tmp_path: Path) -> None:
    code = 'package app\nimport "net"\ntype box struct{ net.Error }\nfunc (box) own() {}\ntype asked interface{ own(); Error() string }\n'
    assert _fits(link_module(tmp_path, {"a.go": code}), "a.go:asked.own") == []


@pytest.mark.parametrize("beside", ["", "type k = string\n"])
@pytest.mark.parametrize("asked", ["interface{ stop(k) }", "i"])
def test_an_alias_declared_in_a_function(tmp_path: Path, beside: str, asked: str) -> None:
    code = f"package app\n{beside}type box struct{{}}\nfunc (box) stop(int) {{}}\nfunc use(w any) {{\ntype k = int\ntype i interface{{ stop(k) }}\nw.({asked}).stop(1)\n}}\n"
    assert link_module(tmp_path, {"a.go": code}).calls("a.go:use", certain=False) == ["a.go:box.stop"]


def test_an_alias_that_each_build_has_for_another_type(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "a.go": "package app\ntype asked interface{ stop(handle) }\ntype box struct{}\nfunc (box) stop(int) {}\n",
            "t_linux.go": "package app\ntype handle = int\n",
            "t_windows.go": "package app\ntype handle = uintptr\n",
        },
    )
    assert _fits(graph, "a.go:asked.stop") == ["a.go:box.stop"]


@pytest.mark.parametrize("named", ["every one", "the next, twice"])
def test_aliases_of_aliases_are_read_once(tmp_path: Path, named: str) -> None:
    names = [f"a{i}" for i in range(40)]
    if named == "every one":  # does not compile, but may be on disk
        aliases = "\n".join(f"type {name} = func({', '.join(names)})" for name in names)
    else:
        aliases = "\n".join(f"type {name} = func({after}, {after})" for name, after in zip(names, [*names[1:], "int"], strict=True))
    code = f"package app\n{aliases}\ntype asked interface{{ stop(a0) }}\ntype t struct{{}}\nfunc (t) stop(a0) {{}}\nfunc use(x asked) {{ x.stop(nil) }}\n"
    assert link_module(tmp_path, {"a.go": code}).calls("a.go:use", certain=False) == ["a.go:t.stop"]


def test_a_call_through_an_embedded_type_made_from_an_outside_interface(tmp_path: Path) -> None:
    code = """
        package app
        import "io"
        type w io.Writer
        type t struct{ w }
        type s struct{}
        func (s) Write(p []byte) (int, error) { return 0, nil }
        func (t) Write(p []byte) (int, error) { return 0, nil }
        type u struct{ w }
        func use(x u) { x.Write(nil) }
    """
    assert link_module(tmp_path, {"a.go": code}).calls("a.go:use", certain=False) == ["a.go:t.Write"]


#: What `x.Stop()` calls on a `box`: the files, the certain targets and the possible ones.
STOPPED = {
    "an interface in an interface, beside a deeper type": (
        {
            "b.go": "type a interface{ Stop() }\ntype b interface{ a; More() }\ntype c struct{}\nfunc (c) Stop() {}\ntype d struct{ c }\ntype box struct{ b; d }"
        },
        ["b.go:a.Stop"],
        ["b.go:c.Stop"],
    ),
    "the method of a type per build is deeper": (
        {
            "b.go": "type a struct{}\nfunc (a) Stop() {}\ntype box struct{ a; t }",
            "t_linux.go": "type t struct{ c1 }\ntype c1 struct{}\nfunc (c1) Stop() {}",
            "t_windows.go": "type t struct{ c2 }\ntype c2 struct{}\nfunc (c2) Stop() {}",
        },
        ["b.go:a.Stop"],
        [],
    ),
    "each of two types has it in a build of its own": (
        {
            "b.go": "type box struct{ s; t }",
            "t_linux.go": "type t struct{}\nfunc (t) Stop() {}\ntype s struct{}",
            "t_windows.go": "type s struct{}\nfunc (s) Stop() {}\ntype t struct{}",
        },
        [],
        ["t_linux.go:t.Stop", "t_windows.go:s.Stop"],
    ),
    "the same types in both, each method in one": (
        {
            "b.go": "type s struct{}\ntype t struct{}\ntype box struct{ s; t }",
            "t_linux.go": "func (t) Stop() {}",
            "t_windows.go": "func (s) Stop() {}",
        },
        [],
        ["t_linux.go:t.Stop", "t_windows.go:s.Stop"],
    ),
    "no build lacks an embedded type": (
        {
            "b.go": "type c struct{}\nfunc (c) Stop() {}\ntype d struct{ c }\ntype box struct{ t; d }",
            "t_linux.go": "type t struct{}\nfunc (t) Stop() {}",
            "t_windows.go": "type t struct{}\nfunc (t) Stop() {}",
        },
        [],
        ["t_linux.go:t.Stop", "t_windows.go:t.Stop"],
    ),
    "an embedded type of one system, its method deeper than the other": (
        {
            "b.go": "type c struct{}\nfunc (c) Stop() {}\ntype d struct{ c }\ntype box struct{ t; d }",
            "t_linux.go": "type t struct{}\nfunc (t) Stop() {}",
        },
        ["t_linux.go:t.Stop"],
        [],
    ),
    "a deeper one where the build lacks the nearer": (
        {
            "b.go": "type s struct{}\ntype c struct{}\nfunc (c) Stop() {}\ntype t struct{ c }\ntype box struct{ s; t }",
            "t_linux.go": "func (s) Stop() {}",
        },
        [],
        ["b.go:c.Stop", "t_linux.go:s.Stop"],
    ),
}


@pytest.mark.parametrize("name", STOPPED)
def test_the_method_that_a_selector_means(tmp_path: Path, name: str) -> None:
    files, certain, possible = STOPPED[name]
    graph = link_module(
        tmp_path,
        {path: f"package app\n{source}\n" for path, source in files.items()} | {"use.go": "package app\nfunc use(x box) { x.Stop() }\n"},
    )
    assert graph.calls("use.go:use") == certain
    assert sorted(set(graph.calls("use.go:use", certain=False)) - set(certain)) == possible


@pytest.mark.parametrize("fields", ["h; *testing.T", "*testing.T; h"])
def test_a_method_that_the_library_promotes_from_deeper(tmp_path: Path, fields: str) -> None:
    code = f'package app\nimport "testing"\ntype h struct{{}}\nfunc (h) Fatalf() {{}}\ntype box struct{{ {fields} }}\nfunc use(x box) {{ x.Fatalf() }}\n'
    assert link_module(tmp_path, {"a.go": code}).calls("a.go:use") == ["a.go:h.Fatalf"]


def test_an_embedded_error_comes_before_a_deeper_method(tmp_path: Path) -> None:
    code = 'package app\ntype c struct{}\nfunc (c) Error() string { return s }\nconst s = ""\ntype b struct{ c }\ntype box struct{ error; b }\nfunc use(x box) { x.Error() }\n'
    assert "a.go:c.Error" not in link_module(tmp_path, {"a.go": code}).calls("a.go:use")


def test_an_alias_of_a_type_parameter_in_a_function(tmp_path: Path) -> None:
    code = "package app\ntype box struct{}\nfunc (box) stop(int) {}\nfunc use[T any](w any, v T) {\ntype k = T\nw.(interface{ stop(k) }).stop(v)\n}\n"
    assert link_module(tmp_path, {"a.go": code}).calls("a.go:use", certain=False) == ["a.go:box.stop"]


def test_an_interface_that_lacks_the_method_in_one_build_gets_none_from_outside(tmp_path: Path) -> None:
    files = {
        "t_linux.go": "package app\ntype i interface{ Stop() }\n",
        "t_windows.go": "package app\ntype i interface{}\n",
        "a.go": "package app\ntype j i\ntype t struct{}\nfunc (t) Stop() {}\nfunc use(x j) { x.Stop() }\n",
    }
    graph = link_module(tmp_path, files)
    assert not [e.target_id for e in graph.added if e.target_id.startswith("<external>")]
    assert "a.go:t.Stop" in graph.calls("a.go:use", certain=False)


@pytest.mark.parametrize("other, fits", [("linux", ["t.go:t.Stop"]), ("windows", [])])
def test_a_type_fits_only_an_interface_that_a_build_has_with_it(tmp_path: Path, other: str, fits: list[str]) -> None:
    files = {
        "t.go": "//go:build linux\n\npackage app\ntype t struct{}\nfunc (t) Stop() {}\n",
        "i.go": f"//go:build {other}\n\npackage app\ntype i interface{{ Stop() }}\nfunc use(x i) {{ x.Stop() }}\n",
    }
    assert link_module(tmp_path, files).calls("i.go:use", certain=False) == fits


MADE_FROM = {
    "a struct": {"b.go": "package app\ntype box from\n"},
    "a struct, in one build": {"b_linux.go": "package app\ntype box from\n", "b_windows.go": "package app\ntype box struct{}\n"},
    "an alias, in one build": {
        "b_linux.go": "package app\ntype box struct{ e }\ntype e = from\n",
        "b_windows.go": "package app\ntype box struct{ e }\ntype e struct{}\n",
    },
}


@pytest.mark.parametrize("name", MADE_FROM)
def test_a_type_made_from_another_has_what_that_embeds(tmp_path: Path, name: str) -> None:
    files = {
        "a.go": "package app\ntype c struct{}\nfunc (c) Stop() {}\ntype from struct{ c }\nfunc (box) Own() {}\n",
        "use.go": "package app\ntype asked interface{ Stop(); Own() }\nfunc use(x asked) { x.Stop() }\n",
    }
    assert "a.go:c.Stop" in link_module(tmp_path, files | MADE_FROM[name]).calls("use.go:use", certain=False)


def test_a_type_with_methods_made_from_an_outside_type_makes_that_no_interface(tmp_path: Path) -> None:
    code = """
        package app
        import "example.com/env"
        type vars env.Vars
        func (v vars) Get(name string) string { return env.Vars(v).Get(name) }
        func (vars) Close() {}
        type asked interface{ Get(string) string; Close(); Lookup() }
        func use(x asked) { x.Get("a") }
    """
    graph = link_module(tmp_path, {"a.go": code})
    assert graph.calls("a.go:vars.Get") == []
    assert graph.calls("a.go:use", certain=False) == []


@pytest.mark.parametrize("wanted", ["json.Marshaler", "interface{ own() int; json.Marshaler }"])
def test_a_method_that_the_library_declares_for_each_build_is_certain(tmp_path: Path, wanted: str) -> None:
    """`encoding/json` has its `Marshaler` in two files, one for each value of an experiment."""
    code = f"""
        package app
        import "encoding/json"
        type t struct{{ json.Marshaler }}
        func (t) MarshalJSON() ([]byte, error) {{ return nil, nil }}
        func (t) own() int {{ return 0 }}
        func use(x {wanted}) {{ x.MarshalJSON() }}
    """
    graph = link_module(tmp_path, {"a.go": code})
    assert [name.rpartition(".")[2] for name in graph.calls("a.go:use")] == ["MarshalJSON"]


def test_a_library_type_with_a_declaration_for_each_build_hides_a_deeper_method(tmp_path: Path) -> None:
    code = """
        package app
        import "encoding/json"
        type c struct{}
        func (c) MarshalJSON() ([]byte, error) { return nil, nil }
        type d struct{ c }
        type t struct{ json.RawMessage; d }
        func use(v t) { v.MarshalJSON() }
    """
    assert link_module(tmp_path, {"a.go": code}).calls("a.go:use") == []
