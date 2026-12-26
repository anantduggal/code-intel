"""A Go type handed over as an interface: the place depends on the methods the interface asks for."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import one_for_each_pair, places_of
from code_intel.models import Edge
from code_intel.tests.go_fixture import RecordingGraph, link_module

pytest.importorskip("tree_sitter_go")

LIB = """
    package app
    type Store interface { Load() int; Save() }
    type Disk struct{ path string }
    func (*Disk) Load() int { return 0 }
    func (*Disk) Save() {}
    func (*Disk) Close() {}
    type Missing struct{}
    func (*Missing) Error() string { return "" }
    func (*Missing) Code() int { return 1 }
    func New() *Disk { return nil }
    func Both() (*Disk, *Missing) { return nil, nil }
    func take(name string, s ...Store) {}
    type box struct { name string; s Store }
"""
# what the type offers and what the interface asks: a change to either breaks the place
DISK, MISSING = ["Disk.Load", "Disk.Save", "Store.Load", "Store.Save"], ["Missing.Error"]


def _given(graph: RecordingGraph) -> list[Edge]:
    """The links of places that hand a value over."""
    return [e for e in graph.added if "via_interface" in (e.metadata or {})]


def _handed(tmp_path: Path, code: str) -> list[str]:
    """What the code of f.go depends on by handing it over, sorted."""
    graph = link_module(tmp_path, {"lib.go": LIB, "f.go": f"package app\n{code}\n"})
    edges = [e for e in _given(graph) if e.source_id.startswith("f.go:")]
    assert all(e.confidence == (1.0 if e.type == EdgeType.USES_TYPE else 0.8) and "lacks" not in e.metadata for e in edges)
    return sorted({e.target_id.split(":")[1] for e in edges})


@pytest.mark.parametrize(
    "code, methods",
    [
        ("func f() error { return &Missing{} }", MISSING),
        ("func f() (int, error) { return 1, &Missing{} }", MISSING),
        ("func f() (s Store, err error) { return Both() }", sorted(DISK + MISSING)),
        ("func f() Store { return New() }", DISK),
        ("func f() { g := func() error { return &Missing{} }; g() }", MISSING),
        ("func f() *Missing { g := func() error { return nil }; g(); return &Missing{} }", []),
        ('func f() { take("a", New(), nil) }', DISK),
        ("func f(d *Disk) { var s Store = d; _ = s }", DISK),
        ("func f(d *Disk) { var s Store; s = d; _ = s }", DISK),
        ("var _ Store = (*Disk)(nil)", DISK),
        ('var stores = map[string]Store{"a": &Disk{}}', DISK),
        ("var list = []Store{New()}", DISK),
        ("var boxes = []box{{s: &Disk{}}}", DISK),
        ('var one = box{"a", &Disk{}}', DISK),
        ("func f(c chan Store) { c <- &Disk{} }", DISK),
        ("func f(list []Store) { list = append(list, New()) }", DISK),
        ("type stores []Store\nfunc f(list, more stores) { list = append(list, more...) }", []),  # a list as it is, and no element of it
        ("type stores []Store\nfunc f(list, more stores) { list = append(list, New(), more[0]) }", DISK),
        # a function out of a list: the grammar reads the index as a type
        ("func f(all []func(Store), n int) { all[n](New()) }", DISK),
        ("type T func(Store) *Disk\ntype r struct{ all []T; at int; in *r }\nfunc f(x *r) { x.all[x.at](New()) }", DISK),
        ("type T func(Store) *Disk\ntype r struct{ all map[int]T; at int; in *r }\nfunc f(x *r) { x.in.all[x.at](New()) }", DISK),
        ("type T = func(Store, int) *Disk\ntype r struct{ all []T; at int; in *r }\nfunc f(x *r) { x.in.all[x.at](New(), 1) }", DISK),
        ("type T func(int) *Disk\ntype r struct{ all []T; at int }\nfunc f(x *r) { var s Store = x.all[x.at](1); _ = s }", DISK),
        ("func f() { _ = Store(New()) }", DISK),
        ("func f(s Store) { _ = s.(*Disk) }", DISK),
        ("func f(err error) { switch err.(type) { case *Missing: } }", MISSING),
        ("func f(x interface{ Close() }) {}\nfunc g() { f(New()) }", ["Disk.Close", "interface#f-1.Close"]),
        ("type Loader interface{ Load() int }\nfunc f(s Store) Loader { return s }", ["Loader.Load", "Store.Load"]),
        ("func f(s Store) bool { return s == New() }", DISK),
        ("func f(s Store) bool { return New() != s }", DISK),
        ("type Loader interface{ Load() int }\nfunc f(s Store, l Loader) bool { return l == s }", ["Loader.Load", "Store.Load"]),
        ("func f(d *Disk, e *Disk) bool { return d == e && d != nil }", []),
        ("func f(s Store) { switch s { case New(): } }", DISK),
        ("func f() { switch s := Store(nil); s { case New(): } }", DISK),
        ("func f(m map[Store]int) { _ = m[New()] }", DISK),
        ("func f(m map[Store]int) { delete(m, New()) }", DISK),
        ("func f(s Store, ds []*Disk) { for _, s = range ds {} }", DISK),
        ("func f(s Store, ds []*Disk) { for _, s := range ds { _ = s } }", []),
        ("func f(s Store, c chan *Disk) { select { case s = <-c: } }", DISK),
        ("type C[T Store] struct{}\nvar c C[*Disk]", DISK),
        ("type C[T Store] struct{}\nfunc f(c C[*Disk]) {}", DISK),
        ('func two() (string, *Disk) { return "", nil }\nfunc f() { take(two()) }', DISK),
        ('func two() (string, *Disk, *Disk) { return "", nil, nil }\nfunc f() { take(two()) }', DISK),
        ("func put[T any](t T) {}\nfunc f() { put[Store](New()) }", DISK),
        ("func put[T any](n int, t ...T) {}\nfunc f() { put[Store](1, New(), New()) }", DISK),
        ("func put[T any](n int, t T) {}\nfunc f() { put[error](1, &Missing{}) }", MISSING),
        ("type M struct{}\nfunc (M) put(s Store) {}\nfunc f(m M) { M.put(m, New()) }", DISK),
        ("type M struct{}\nfunc (*M) put(s Store) {}\nfunc f(m *M) { (*M).put(m, New()) }", DISK),
        ("type E error\nfunc f() { var e E = &Missing{}; _ = e }", MISSING),
        (
            "type T interface{ Close() }\ntype P[T any, PT interface{ *T; Load() int }] struct{}\nfunc f(p P[Disk, *Disk]) {}",
            ["Disk.Load", "interface#P-1.Load"],
        ),
        ("type S Store\nfunc f() { var s S = New(); _ = s }", DISK),
    ],
)
def test_a_place_that_hands_a_type_over_depends_on_the_methods_asked_for(tmp_path: Path, code: str, methods: list[str]) -> None:
    assert _handed(tmp_path, code) == methods


def test_each_place_that_hands_a_type_over_is_told(tmp_path: Path) -> None:
    code = """
        package app
        func f(d *Disk) {
            take("a", d)
            take("b", d,
                New())
            var s Store = d
            _ = s
        }
    """
    graph = link_module(tmp_path, {"lib.go": LIB, "f.go": code})
    handed = [e for e in _given(graph) if e.source_id == "f.go:f:Function"]
    links, _dangling, _double = one_for_each_pair(handed, graph.node_ids())
    places = {target.split(":")[1]: places_of(link.metadata) for (_user, target, _kind), link in links.items()}
    assert places == {method: [[3], [4], [5], [6]] for method in DISK}


@pytest.mark.parametrize(
    "code, lacks",
    [
        ("type Old struct{}\nfunc (Old) Load() int { return 0 }\nfunc f() Store { return Old{} }", {"Store.Save": "Old"}),
        ("type Old struct{}\nfunc (Old) Load() int { return 0 }\nfunc (Old) Save(n int) {}\nfunc f() Store { return Old{} }", {"Store.Save": "Old"}),
        (
            "type Old struct{}\nfunc (Old) Load() int { return 0 }\ntype Bare struct{}\nfunc f() []Store { return []Store{New(), Bare{}, Old{}} }",
            {"Store.Load": "Bare", "Store.Save": "Bare, Old"},
        ),
        ("type Old struct{}\nfunc (Old) Load() int { return 0 }\nvar _ Store = Old{}", {"Store.Save": "Old"}),
        ("type part struct{ Store }\nfunc f() Store { return part{} }", {}),
        ("type part struct{ *Disk }\nfunc f() Store { return part{} }", {}),
        ("type made struct{ other.Kept }\nfunc f() Store { return made{} }", {}),
        ("func f(k other.Kept) Store { return k }", {}),
        ("func f(k Generated) Store { return k }", {}),
        ("type DB interface{ Exec(q string, args ...interface{}) (sql.Result, error) }\nfunc f(db *sql.DB) DB { return db }", {}),
        ("type DB interface{ Exec(q string) error }\nfunc f(db *sql.DB) DB { return db }", {"DB.Exec": "DB"}),
        ("type DB interface{ Drop() }\nfunc f(db *sql.DB) DB { return db }", {"DB.Drop": "DB"}),
        ("type Conn interface{ Read(b []byte) (int, error); Close() error }\nfunc f(c *net.TCPConn) Conn { return c }", {}),
        ("type Box[T any] interface{ Get() T }\ntype held struct{}\nfunc (held) Get() string { return \"\" }\nfunc f() Box[string] { return held{} }", {}),
        ("func f[T Store](t T) Store { return t }", {}),
        ("type Maker[T any] interface{ Make(t T) *T }\ntype List[T any, M Maker[T]] struct{ made M }\ntype ints struct{}\nfunc (ints) Make(n int) *int { return &n }\ntype Some = List[int, ints]", {}),
        ("type Maker[T any] interface{ Make(t T) *T }\ntype List[T any, M Maker[T]] struct{ made M }\ntype ints struct{}\nfunc (ints) Make(n int) *int { return &n }\ntype Some = List[string, ints]", {"Maker.Make": "ints"}),
        ("type mine struct{}\nfunc (mine) node() {}\nfunc f() box.Node { return mine{} }", {"Node.node": "mine"}),
        ("type own struct{ box.Node; node int }\nfunc f() box.Node { return own{} }", {}),
        ("type own struct{ *in }\ntype in struct{ box.Node }\nfunc (own) node(n int) {}\nfunc f() box.Node { return own{} }", {}),
        ("type own struct{ in; node int }\ntype in struct{}\nfunc f() box.Node { return own{} }", {"Node.node": "own"}),
        ("type own struct{ box.Loud }\nfunc (own) node() {}\nfunc f() box.Node { return own{} }", {"Node.node": "own"}),
        ("type own struct{ base }\nfunc (own) seal(n int) {}\nfunc f() Sealer { return own{} }", {"Sealer.seal": "own"}),
        ("type own struct{ base; seal int }\nfunc f() Sealer { return own{} }", {"Sealer.seal": "own"}),
        ("type own struct{ Sealer; seal int }\nfunc f() Sealer { return own{} }", {"Sealer.seal": "own"}),
        ("type own struct{ mid }\ntype mid struct{ base }\nfunc (mid) seal(n int) {}\nfunc f() Sealer { return own{} }", {"Sealer.seal": "own"}),
        ("type own struct{ base; more }\ntype more struct{ base }\nfunc f() Sealer { return own{} }", {}),
        ("type own struct{ less; more }\ntype less struct{ base }\ntype more struct{ base }\nfunc f() Sealer { return own{} }", {"Sealer.seal": "own"}),
    ],
    ids=[
        "none of that name", "another signature", "several on one line", "at the top of a file", "the interface is in it", "by a type in it",
        "a type of another module is in it", "a type of another module", "a type that no file declares", "the standard library has it",
        "it has it with another signature", "it does not have it", "by a type without export", "with a type argument", "a type parameter", "a constraint with another argument in it",
        "one that does not hold for it",
        "a method without export of another package", "a field of that name before it", "a method of that name before it", "a field of that name alone",
        "a type of that package hides it further in", "in one package its own method hides it", "in one package a field hides it", "and that of the interface itself",
        "a method hides it one deeper", "the nearer one counts", "two at one depth are none",
    ],
)  # fmt: skip
def test_a_type_that_surely_lacks_a_method_is_named(tmp_path: Path, code: str, lacks: dict[str, str]) -> None:
    head = 'package app\nimport ("database/sql"; "net"; "example.com/other"; "shop/box")\nvar _ box.Node\nvar _ sql.DB\nvar _ net.Conn\nvar _ other.Kept\n'
    box = "package box\ntype Node interface{ node() }\ntype Base struct{}\nfunc (Base) node() {}\ntype Loud struct{ Base }\nfunc (Loud) node(n int) {}\n"
    sealed = "package app\ntype Sealer interface{ seal() }\ntype base struct{}\nfunc (base) seal() {}\n"
    graph = link_module(tmp_path, {"lib.go": LIB, "f.go": f"{head}{code}\n", "box/box.go": box, "sealed.go": sealed})
    links, _dangling, _double = one_for_each_pair(_given(graph), graph.node_ids())
    assert {target.split(":")[1]: said for (_u, target, _k), e in links.items() if (said := e.metadata.get("lacks"))} == lacks


def test_a_type_of_a_package_that_is_not_there_can_be_any(tmp_path: Path) -> None:
    """Two files import three such packages each. Nobody can tell which of them is ``cel``, and it stands under other paths in each file."""
    lib = 'package app\nimport ("x.dev/cel"; "x.dev/ext"; "x.dev/one")\ntype Gives interface{ Give(cel.Arg) (ext.Lib, error) }\nvar _ one.Kept\n'
    for made, lacks in (("(a cel.Arg) (ext.Lib, error)", None), ("(a cel.Arg) error", "Made"), ("(n int) (ext.Lib, error)", None)):
        code = f'package app\nimport ("x.dev/cel"; "x.dev/ext"; "x.dev/two")\ntype Made struct{{ two.Kept; a cel.Arg; b ext.Lib }}\nfunc (Made) Give{made} {{ panic(1) }}\n'
        root = tmp_path / str(len(made))
        root.mkdir()
        graph = link_module(root, {"lib.go": lib, "f.go": f"{code}var _ Gives = Made{{}}\n"})
        asked = [e for e in _given(graph) if e.type == EdgeType.USES_TYPE]
        assert [e.metadata.get("lacks") for e in asked] == [lacks], made


def test_a_place_that_is_surer_than_the_first_makes_the_link(tmp_path: Path) -> None:
    """In `first` the type depends on the build, in `then` it does not."""
    files = {
        "lib.go": "package app\ntype Store interface{ Load() }\ntype Disk struct{}\nfunc (Disk) Load() {}\ntype Tape struct{}\nfunc (Tape) Load() {}\nfunc take(s Store) {}\n",
        "a_linux.go": "package app\nfunc open() Disk { return Disk{} }\n",
        "a_windows.go": "package app\nfunc open() Tape { return Tape{} }\n",
        "f.go": "package app\nfunc f() {\n\ttake(open())\n\ttake(Disk{})\n}\n",
    }
    graph = link_module(tmp_path, files)
    to_disk = (EdgeType.REFERENCES, "f.go:f:Function", "lib.go:Disk.Load:Method")
    links = [e for e in graph.added if (e.type, e.source_id, e.target_id) == to_disk]
    assert [((e.metadata or {})["source_line"], e.confidence) for e in links] == [(3, 0.5), (4, 0.8)]


def test_the_blank_identifier_has_no_type(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "f.go": """
        package app
        type Store interface { Load() }
        type Disk struct{}
        func (*Disk) Load() {}
        var _ Store = &Disk{}
        func open() *Disk { return nil }
        func f() { _ = open() }
    """
        },
    )
    assert {e.source_id for e in graph.added if e.type == EdgeType.REFERENCES} == {"f.go:f.go:File"}


@pytest.mark.parametrize(
    "wanted, methods",
    [
        ("io.Closer", ["Pipe.Close"]),
        ("io.ReadCloser", ["Pipe.Close", "Pipe.Read"]),
        ("http.File", ["Pipe.Close", "Pipe.Read", "Pipe: Readdir", "Pipe: Seek", "Pipe: Stat"]),  # which it lacks: Go refuses this
        ("fmt.Stringer", ["Pipe: String"]),
        ("other.Closer", []),
        ("Mine", ["Mine.Own", "Pipe.Close", "Pipe.Own"]),
    ],
)
def test_the_standard_librarys_interfaces_are_known(tmp_path: Path, wanted: str, methods: list[str]) -> None:
    code = f"""
        package app
        import ("fmt"; "io"; "net/http"; "example.com/other")
        type Mine interface {{ io.Closer; Own() }}
        type Pipe struct{{}}
        func (*Pipe) Close() error {{ return nil }}
        func (*Pipe) Read(b []byte) (int, error) {{ return 0, nil }}
        func (*Pipe) Own() {{}}
        func f(p *Pipe) {{ var x {wanted} = p; x.Close() }}
    """
    graph = link_module(tmp_path, {"f.go": code})
    told = [(e.target_id.split(":")[1], e.metadata.get("asks_for")) for e in _given(graph)]
    assert sorted(f"{target}: {lacks}" if lacks else target for target, lacks in told) == methods
    called = graph.calls("f.go:f", certain=False)
    assert called == (["f.go:Pipe.Close"] if wanted == "Mine" else [])  # a call on another module's interface links to nothing


@pytest.mark.parametrize(
    "code, methods",
    [
        ("_ = &http.Client{Transport: p}", ["Pipe.RoundTrip"]),
        ("var c http.Client; c.Transport = p", ["Pipe.RoundTrip"]),
        ('http.Handle("/", p)', ["Pipe.ServeHTTP"]),
        ('mux := http.NewServeMux(); mux.Handle("/", p)', ["Pipe.ServeHTTP"]),
        ("var target error; _ = errors.Is(target, p)", ["Pipe.Error"]),
        ("var b bytes.Buffer; b.ReadFrom(p)", ["Pipe.Read"]),
        ('fmt.Println(p); strings.ToUpper("a")', []),
        ("http.DefaultClient.Transport = p", ["Pipe.RoundTrip"]),
        ("http.DefaultTransport = p", ["Pipe.RoundTrip"]),
        ('http.DefaultServeMux.Handle("/", p)', ["Pipe.ServeHTTP"]),
        ("_ = &os.PathError{Err: p}", ["Pipe.Error"]),
        ("var e os.PathError; e.Err = p", ["Pipe.Error"]),
        ("_, cancel := context.WithCancelCause(context.Background()); cancel(p)", ["Pipe.Error"]),
        ("_ = &Client{Transport: p}", ["Pipe.RoundTrip"]),
        ('Handle("/", p)', ["Pipe.ServeHTTP"]),
    ],
)
def test_what_the_standard_library_is_given_depends_on_what_it_asks(tmp_path: Path, code: str, methods: list[str]) -> None:
    source = f"""
        package app
        import ("bytes"; "context"; "errors"; "fmt"; "net/http"; . "net/http"; "os"; "strings")
        type Pipe struct{{}}
        func (*Pipe) RoundTrip(r *http.Request) (*http.Response, error) {{ return nil, nil }}
        func (*Pipe) ServeHTTP(w http.ResponseWriter, r *http.Request) {{}}
        func (*Pipe) Error() string {{ return "" }}
        func (*Pipe) Read(b []byte) (int, error) {{ return 0, nil }}
        func f(p *Pipe) {{ {code} }}
    """
    graph = link_module(tmp_path, {"f.go": source})
    assert [e.target_id.split(":")[1] for e in _given(graph)] == methods


@pytest.mark.parametrize(
    "code",
    [
        "func f(d *Disk) *Disk { var e *Disk = d; e = d; return e }",
        "func f(s Store) Store { return s }",
        "func f(x any) { f(New()) }",
        "type Wide interface{ Store; Close() }\nfunc f(w Wide) Store { return w }",  # the same methods, whatever they become
        "func f() error { return nil }",
    ],
)
def test_nothing_is_handed_over_as_an_interface(tmp_path: Path, code: str) -> None:
    assert _handed(tmp_path, code) == []


def test_a_package_type_hides_a_builtin_one_of_its_name(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "a.go": 'package app\nfunc f(s string, e error) error { s.Show(); e.Fix(); return &Missing{} }\ntype Missing struct{}\nfunc (*Missing) Error() string { return "" }\n',
            "b.go": "package app\ntype (\n\tstring struct{}\n\terror struct{}\n)\nfunc (string) Show() {}\nfunc (error) Fix() {}\n",
            "other/o.go": 'package other\nimport "shop"\nfunc g() { var s string; s.Show() }\n',
        },
    )
    assert graph.calls("a.go:f") == ["b.go:string.Show", "b.go:error.Fix"]
    assert graph.calls("other/o.go:g") == []
    assert not _given(graph)


ASKS = """
    package app
    type Loader interface { Load() int }
    type Closer interface { Close() error }
    type LoadCloser interface { Load() (int, error); Close() error }
    type File struct{}
    func (*File) Load() int { return 0 }
    type Writer interface { WriteString(string) (int, error) }
"""
FILE = {"File.Load": 0.8, "Loader.Load": 1.0}


@pytest.mark.parametrize(
    "code, links",
    [
        # Go asks a type for the methods of the value's interface, and an interface for nothing: something may be in there that has both
        ("func f(x Loader) { _ = x.(*File) }", FILE),
        ("func f(x Loader) { _ = x.(Closer) }", {}),
        ('import "io"\nfunc f(x Loader) { _ = x.(io.Closer) }', {}),
        ("func f(x Loader) { _ = x.(interface{ Close() error }) }", {}),
        ("func f(x Loader) { _ = x.(error) }", {}),
        ("func f[T any](x Loader) { _ = x.(T) }", {}),
        # but for a method that both ask for, in one shape or in two: `go vet` refuses two
        ("func f(x Loader) { _ = x.(LoadCloser) }", {"LoadCloser.Load": 0.5, "Loader.Load": 0.5}),
        # a type from outside is asked as well; where nobody can tell what it is, that is possible
        ('import "bytes"\nfunc f(w Writer) { _ = w.(*bytes.Buffer) }', {"Writer.WriteString": 1.0}),
        ('import "example.com/gone"\nfunc f(x Loader) { _ = x.(gone.Thing) }', {"Loader.Load": 0.5}),
        # a type switch, case by case
        ("func f(x Loader) { switch x.(type) { case Closer: case error, nil: } }", {}),
        ("func f(x Loader) { switch x.(type) { case Closer, *File: } }", FILE),
    ],
)
def test_an_assertion_asks_a_type_and_no_interface(tmp_path: Path, code: str, links: dict[str, float]) -> None:
    graph = link_module(tmp_path, {"lib.go": ASKS, "f.go": f"package app\n{code}\n"})
    assert {e.target_id.split(":")[1]: e.confidence for e in _given(graph)} == links
