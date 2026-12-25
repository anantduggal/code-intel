"""Go: a generic function or type gives back the caller's own types, written out or inferred from the arguments."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.tests.go_fixture import go_of_the_facts, link_module
from pipeline.languages.go_std import read_release, std_declarations, std_name

pytest.importorskip("tree_sitter_go")

OPT = """
    package opt

    type Option[T any] struct{ value T; all []T }
    func Some[T any](v T) Option[T] { return Option[T]{value: v} }
    func (o Option[V]) Value() (V, bool) { return o.value, true }
    func (o *Option[V]) All() []V { return o.all }

    type Pair[K comparable, V any] struct{ Key K; Val Option[V] }
    type Named[T any] struct{ Option[T]; name string }
    type List[T any] []T
    type Maker[T any] func() T
    type Same[T any] = Option[T]

    func Map[T, U any](xs []T, f func(T) U) []U { return nil }
    func Pick[S ~[]E, E any](s S) E { return s[0] }
    func First[T any](xs ...T) T { return xs[0] }
    func Decode[T any](s string) *T { return nil }
    func Two[A, B any](a A) (A, B) { return a, *new(B) }
"""
APP = """
    package app
    import ("cmp"; "database/sql"; "errors"; "hash/maphash"; "iter"; "maps"; "slices"; "sync"; "sync/atomic"; "shop/opt")
    var _ = []any{cmp.Or[int], errors.New, slices.Max[[]int], maps.Keys[map[int]int], sync.OnceFunc}
    type A struct{}
    func (A) Run() {}
    type B struct{}
    func (B) Go() {}
    type As []A
    type Fail struct{}
    func (*Fail) Error() string { return "" }
    func (*Fail) Code() int { return 1 }
    type Runner interface{ Run() }
"""


def _calls(tmp_path: Path, body: str, params: str = "a A, b B, as As, err error", head: str = "") -> list[str]:
    source = f"{APP}\n    {head}\n    func f({params}) {{ {body} }}\n"
    calls = link_module(tmp_path, {"opt/opt.go": OPT, "a.go": source}).calls("a.go:f")
    return [c.removeprefix("a.go:") for c in calls if not c.startswith("opt/")]


@pytest.mark.parametrize(
    "body, expected",
    [
        ("v, _ := opt.Some(a).Value(); v.Run()", ["A.Run"]),
        ("v, _ := opt.Some[B](b).Value(); v.Go()", ["B.Go"]),
        ("var o opt.Option[A]; v, ok := o.Value(); v.Run(); o.All()[0].Run()", ["A.Run", "A.Run"]),
        ("o := opt.Option[*B]{}; v, _ := o.Value(); v.Go()", ["B.Go"]),
        ("var p opt.Pair[A, B]; p.Key.Run(); v, _ := p.Val.Value(); v.Go()", ["A.Run", "B.Go"]),
        ("var n opt.Named[A]; v, _ := n.Value(); v.Run()", ["A.Run"]),
        ("var l opt.List[A]; l[0].Run(); for _, x := range l { x.Run() }", ["A.Run", "A.Run"]),
        ("var m opt.Maker[A]; m().Run()", ["A.Run"]),
        ("var s opt.Same[A]; v, _ := s.Value(); v.Run()", ["A.Run"]),
        ("opt.Map([]A{}, func(a A) B { return B{} })[0].Go()", ["B.Go"]),
        ("opt.Pick(as).Run()", ["A.Run"]),
        ("opt.First(b, b).Go(); opt.First(as...).Run()", ["B.Go", "A.Run"]),
        ('opt.Decode[A]("").Run(); d := opt.Decode[B](""); d.Go()', ["A.Run", "B.Go"]),
        ("x, y := opt.Two[A, B](a); x.Run(); y.Go()", ["A.Run", "B.Go"]),
    ],
)
def test_a_call_links_through_a_generic_of_the_module(tmp_path: Path, body: str, expected: list[str]) -> None:
    assert _calls(tmp_path, body) == expected


@pytest.mark.parametrize(
    "body, expected",
    [
        ("if e, ok := errors.AsType[*Fail](err); ok { e.Code() }", ["Fail.Code"]),
        ("once().Run(); x, y := both(); x.Run(); y.Go()", ["A.Run", "A.Run", "B.Go"]),
        ("slices.MaxFunc(as, nil).Run(); slices.Clone(as)[0].Run()", ["A.Run", "A.Run"]),
        ("for _, x := range slices.Backward(as) { x.Run() }", ["A.Run"]),
        ("for x := range slices.Values(as) { x.Run() }", ["A.Run"]),
        (
            "m := map[A]B{}; for k := range maps.Keys(m) { k.Run() }; for k, v := range maps.All(m) { k.Run(); v.Go() }",
            ["A.Run", "A.Run", "B.Go"],
        ),
        ("m := map[A]B{}; slices.Collect(maps.Values(m))[0].Go()", ["B.Go"]),
        ("var p atomic.Pointer[A]; p.Load().Run()", ["A.Run"]),
        ("var seq iter.Seq2[A, B]; for k, v := range seq { k.Run(); v.Go() }", ["A.Run", "B.Go"]),
        ("cmp.Or(a, a).Run()", ["A.Run"]),
        ("var n sql.Null[A]; n.V.Run()", ["A.Run"]),
        ("var h maphash.Hasher[A]; h.Hash(nil, a)", []),
    ],
)
def test_a_call_links_through_a_generic_of_the_standard_library(tmp_path: Path, body: str, expected: list[str]) -> None:
    head = "var once = sync.OnceValue(func() A { return A{} }); var both = sync.OnceValues(func() (A, B) { return A{}, B{} })"
    assert _calls(tmp_path, body, head=head) == expected


def test_a_generic_call_with_written_types_is_a_call(tmp_path: Path) -> None:
    source = f'{APP}\n    func own[T any](x T) T {{ return x }}\n    func f(a A) {{ own[A](a).Run(); opt.Decode[A](""); _ = []A(nil); own[opt.Option[A]](opt.Some(a)) }}\n'
    graph = link_module(tmp_path, {"opt/opt.go": OPT, "a.go": source})
    assert graph.calls("a.go:f") == ["a.go:A.Run", "a.go:own", "opt/opt.go:Decode", "a.go:own", "opt/opt.go:Some"]


def test_a_type_parameter_has_the_methods_of_its_constraint(tmp_path: Path) -> None:
    source = f"{APP}\n    func f[T Runner, U any](xs []T, u U) {{ xs[0].Run(); u.Run() }}\n"
    assert link_module(tmp_path, {"opt/opt.go": OPT, "a.go": source}).calls("a.go:f") == ["a.go:Runner.Run"]


@pytest.mark.parametrize(
    "body",
    [
        "opt.Two(a)",  # B is not known
        "_, y := opt.Two(a); y.Go()",
        "var o opt.Option; v, _ := o.Value(); v.Run()",  # no type written: does not compile
        "opt.Map([]A{}, nil)[0].Go()",
    ],
)
def test_an_unknown_type_argument_gives_no_link(tmp_path: Path, body: str) -> None:
    assert _calls(tmp_path, body) == []


def test_what_a_function_of_the_library_gives_is_known(tmp_path: Path) -> None:
    """`NewRecorder` asks for no interface, and `Body` is a field some calls away."""
    source = """
        package app
        import ("io"; "net/http/httptest")
        type file struct{ io.ReadCloser }
        func (file) Close() error { return nil }
        func f() { w := httptest.NewRecorder(); w.Result().Body.Close() }
        """
    assert link_module(tmp_path, {"a.go": source}).calls("a.go:f") == ["<external>:io.ReadCloser.Close"]


def test_a_declaration_of_the_library_is_written_on_one_line(tmp_path: Path) -> None:
    (tmp_path / "VERSION").write_text("go1.99\n")
    lines = [
        "package far",
        "// Open opens.",
        "func Open(",
        "  name string, // of a file",
        "  mode int,",
        ") (*Box, error) { return nil, nil }",
        "func hidden() {}",
        "var Default = &Box{}",
        "type Box struct {",
        '  Copy func(dst, src []byte, n int) (done int, err error) `json:"copy"`',
        "  Sizes [4]struct { // of each kind",
        "    Size uint32 // in bytes",
        "    Of struct {",
        "      Kind string",
        "      Many int",
        "    }",
        "  }",
        "  own int",
        "}",
    ]
    (tmp_path / "src" / "far").mkdir(parents=True)
    (tmp_path / "src" / "far" / "far.go").write_text("\n".join(lines))
    assert read_release(tmp_path)["packages"] == {
        "far": {
            "": "func Open(string, int) (*Box, error)\n"
            "type Box struct{Copy func(_, _ []byte, _ int) (int, error); Sizes [4]struct { Size uint32; Of struct { Kind string; Many int; }; }}\n"
            "var Default *Box"
        }
    }


def test_each_variable_of_the_library_has_its_type(tmp_path: Path) -> None:
    """Whatever gives it: what another package makes, one that no module can import, a method of another variable, a constant."""
    (tmp_path / "VERSION").write_text("go1.99\n")
    far = [
        "package far",
        'import ("errors"; "far/internal")',
        "var ErrOne = errors.New(`one`)",
        "var ErrTwo = internal.ErrTwo",
        "var Raw = Plain.With('=')",
        "var Plain = make1()",
        "var Bytes = []byte(`x`)",
        "var Usage = func(code int) { Plain.With('x') }",
        "var Hook = hook",
        "var Pad = Plain.With",
        "var once = &Coding{}",
        "var Twice = &once",
        # not said rather than said wrongly: a type that needs its package's name, what a variable gives that is called, what the call decides
        "var Made = errors.Make()",
        "var Called = held()",
        "var held = hook",
        "var Must = must(1)",
        "var Each = each()",
        "func hook() error { return nil }",
        "func must[T any](x T) T { return x }",
        "type Coding struct{}",
        "func make1() (c *Coding) { return nil }",
        "func (c *Coding) With(pad rune) *Coding { return c }",
    ]
    errors = "package errors\ntype Kind struct{}\nfunc New(text string) error { return nil }\nfunc Make() *Kind { return nil }\n"
    files = {
        "far/far.go": "\n".join(far),
        "far/in_unix.go": "//go:build unix\n\npackage far\nvar In = 0\nfunc each() int { return 0 }\n",
        "far/in_windows.go": "package far\nvar In = make1()\nfunc each() string { return `` }\n",
        "far/internal/two.go": 'package internal\nimport "errors"\nvar ErrTwo = errors.New("two")\n',
        "far/internal/script.go": "//go:build ignore\n\npackage internal\nvar ErrTwo = 2\n",
        "errors/errors.go": errors,
    }
    for path, source in files.items():
        (tmp_path / "src" / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "src" / path).write_text(source)
    packages = read_release(tmp_path)["packages"]
    found = {condition: [line for line in lines.splitlines() if line.startswith("var ")] for condition, lines in packages["far"].items()}
    assert found == {
        "": [
            "var Bytes []byte",
            "var ErrOne error",
            "var ErrTwo error",
            "var Hook func() error",
            "var Pad func(rune) *Coding",
            "var Plain *Coding",
            "var Raw *Coding",
            "var Twice **Coding",
            "var Usage func(int)",
        ],
        "unix": ["var In int"],
        "windows": ["var In *Coding"],
    }
    assert packages.keys() == {"far", "errors"}


def test_a_struct_that_each_system_has_with_other_numbers_is_written_once(tmp_path: Path) -> None:
    (tmp_path / "VERSION").write_text("go1.99\n")
    folder = tmp_path / "src" / "far"
    folder.mkdir(parents=True)
    both = "type Mode struct{ At Time }\ntype Time struct{}\nfunc (t Time) Unix() int64 { return 0 }\n"
    (folder / "far.go").write_text(f"package far\n{both}")
    stat = "package far\ntype Stat struct {\n%s\n}\ntype Open struct{ F func(a int, b string) error; N %s }\ntype Way struct{ To %s }\n"
    (folder / "far_linux_amd64.go").write_text("//go:build linux && amd64\n\n" + stat % ("Dev uint64\nAt Time", "int32", "Time"))
    (folder / "far_darwin.go").write_text(stat % ("Dev, Gen int32\nAt Time\nName [16]byte", "int64", "*Mode"))
    assert read_release(tmp_path)["packages"]["far"] == {
        "": "func (Time) Unix() int64\ntype Mode struct{At Time}\ntype Open struct{F func(int, string) error; N int32}\n"
        "type Stat struct{Dev uint64; At Time; Gen int32; Name [16]byte}\ntype Time struct{}",
        "darwin": "type Way struct{To *Mode}",
        "linux && amd64": "type Way struct{To Time}",
    }


def test_the_standard_library_facts_are_those_of_their_release() -> None:
    go = go_of_the_facts()
    release = read_release(Path(go("env", "GOROOT").strip()))
    missing = {
        path: {(condition, line) for condition, lines in known.items() for line in lines.splitlines()}
        - {(condition, line) for condition, lines in release["packages"].get(path, {}).items() for line in lines.splitlines()}
        for path, known in std_declarations().items()
    }
    assert not any(missing.values()), "a declaration changed: write go_std.json again (see go_std.py)"
    names = dict(line.split() for line in go("list", "-f", "{{.ImportPath}} {{.Name}}", "std").splitlines())
    assert {path: std_name(path) for path in std_declarations() if path in names} == {
        path: names[path] for path in std_declarations() if path in names
    }
    listed = list(names)
    importable = {path for path in listed if not {"internal", "vendor"} & set(path.split("/"))}
    assert set(release["packages"]) >= importable, "a package of the standard library is not listed"


@pytest.mark.parametrize("call", ["*Make[int, string](c)", "*lib.Make[int, string](c)", "*lib.One[int](c)"])
def test_a_call_with_type_arguments_behind_a_star(tmp_path: Path, call: str) -> None:
    """The grammar reads `*f[A, B](x)` as a conversion to a pointer, which Go writes with parentheses (spec, "Conversions")."""
    lib = "type Tree[K, V any] struct{}\nfunc (Tree[K, V]) Get() {}\nfunc Make[K, V any](c int) *Tree[K, V] { return nil }\nfunc One[K any](c int) *Tree[K, K] { return nil }\n"
    code = f'package app\nimport "shop/lib"\n{lib}func f(c int) {{ t := {call}; t.Get() }}\nvar _ = lib.One[int]\n'
    where, name = ("lib/lib.go" if "lib." in call else "a.go"), "One" if "One" in call else "Make"
    graph = link_module(tmp_path, {"lib/lib.go": f"package lib\n{lib}", "a.go": code})
    assert graph.calls("a.go:f") == [f"{where}:{name}", f"{where}:Tree.Get"]


_CART_AND_ORDER = """
    package app
    type Cart struct{}
    func (Cart) Add() {}
    type Order struct{}
    func (Order) Add() {}
"""


def test_the_same_method_on_other_type_arguments_gives_another_type(tmp_path: Path) -> None:
    """Two uses of a generic type are equal as types: an answer kept for one must not be given for the other."""
    code = (
        _CART_AND_ORDER
        + """
        type Box[T any] struct{ held T }
        func (b Box[T]) Get() T { return b.held }
        func first(b Box[Cart]) { b.Get().Add(); b.held.Add() }
        func second(b Box[Order]) { b.Get().Add(); b.held.Add() }
    """
    )
    graph = link_module(tmp_path, {"a.go": code})
    assert {name: graph.calls(f"a.go:{name}") for name in ("first", "second")} == {
        "first": ["a.go:Cart.Add", "a.go:Box.Get", "a.go:Cart.Add"],
        "second": ["a.go:Order.Add", "a.go:Box.Get", "a.go:Order.Add"],
    }


def test_type_parameters_of_one_name_have_their_own_constraint(tmp_path: Path) -> None:
    """`T` of one function is not `T` of the next."""
    code = """
        package app
        type Adder interface{ Add() }
        type Other interface{ Add() }
        func first[T Adder](x T) { x.Add() }
        func second[T Other](x T) { x.Add() }
    """
    graph = link_module(tmp_path, {"a.go": code})
    assert {name: graph.calls(f"a.go:{name}") for name in ("first", "second")} == {
        "first": ["a.go:Adder.Add"],
        "second": ["a.go:Other.Add"],
    }


def test_types_of_one_name_in_two_functions_and_in_two_blocks(tmp_path: Path) -> None:
    """Each is the one of its block, also where one function has two of a name."""
    code = (
        _CART_AND_ORDER
        + """
        func early(a interface{ Add() }) { a.Add() }
        func first() { type part struct{ Cart }; type own struct{ part }; own{}.Add(); early(own{}) }
        func second() { type part struct{ Order }; type own struct{ part }; own{}.Add(); early(own{}) }
        func third(b bool) {
            if b { type own struct{ Cart }; own{}.Add() } else { type own struct{ Order }; own{}.Add() }
        }
    """
    )
    graph = link_module(tmp_path, {"a.go": code})
    assert [[t for t in graph.calls(f"a.go:{name}") if t.endswith(".Add")] for name in ("first", "second", "third")] == [
        ["a.go:Cart.Add"],
        ["a.go:Order.Add"],
        ["a.go:Cart.Add", "a.go:Order.Add"],
    ]
