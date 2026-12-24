"""Go type parameters in a body: each has the methods of its constraint, and constraints can name each other."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.go_fixture import link_module

pytest.importorskip("tree_sitter_go")

# the shape of a numeric library: a vector of elements, and what works on both
ARITH = """
    package arith
    type Elt any
    type Fp[E Elt] interface { *E; Inv(x *E) }
    type Vec[V ~[]E, E Elt] interface { ~[]E; Half() V; Dot(x V) E }
    func NewVec[V Vec[V, E], E Elt](n uint) V { return make(V, n) }
"""
HEAD = 'package app\nimport "shop/arith"\n'
GADGET = "type Gadget[V arith.Vec[V, E], E arith.Elt] interface { Eval(in V) V; Open() (V, error) }\n"
BOX = "type Box[G Gadget[V, E], V arith.Vec[V, E], E arith.Elt, F arith.Fp[E]] struct { g G; v V; all []V; f F }\n"


@pytest.mark.parametrize(
    "body, calls",
    [
        ("b.v.Half()", ["Vec.Half"]),
        ("b.v.Half().Half().Half().Half()", ["Vec.Half"]),
        ("b.all[0].Half()", ["Vec.Half"]),
        ("for _, v := range b.all { v.Half() }", ["Vec.Half"]),
        ("b.g.Eval(b.v).Half()", ["Gadget.Eval", "Vec.Half"]),
        ("v, _ := b.g.Open(); v.Half()", ["Gadget.Open", "Vec.Half"]),
        ("v := arith.NewVec[W](3); v.Half()", ["NewVec", "Vec.Half"]),
        ("f := K(new(X)); f.Inv(nil)", ["Fp.Inv"]),
        ("K(&b.v[0]).Inv(nil)", ["Fp.Inv"]),
        ("b.other()", ["Box.other"]),
    ],
)
def test_a_method_knows_the_constraints_of_its_receivers_type(tmp_path: Path, body: str, calls: list[str]) -> None:
    """The receiver gives the type parameters names of its own, in the order of the type's."""
    code = f"{HEAD}{GADGET}{BOX}func (b *Box[H, W, X, K]) other() {{}}\nfunc (b *Box[H, W, X, K]) run() {{ {body} }}\n"
    graph = link_module(tmp_path, {"arith/arith.go": ARITH, "a.go": code})
    assert sorted({t.split(":", 1)[1] for t in graph.calls("a.go:Box.run")}) == calls


def test_constraints_of_a_function_can_name_a_later_parameter(tmp_path: Path) -> None:
    code = f"{HEAD}{GADGET}func run[G Gadget[V, E], V arith.Vec[V, E], E arith.Elt](g G) {{ v, _ := g.Open(); v.Half() }}\n"
    graph = link_module(tmp_path, {"arith/arith.go": ARITH, "a.go": code})
    assert graph.calls("a.go:run") == ["a.go:Gadget.Open", "arith/arith.go:Vec.Half"]


def test_a_type_parameter_ends_with_its_declaration(tmp_path: Path) -> None:
    code = """
        package app
        type Saver interface { Save() }
        type V struct{}
        func (V) Save() {}
        func f[V Saver](v V) { v.Save() }
        func g(v V) { v.Save() }
    """
    graph = link_module(tmp_path, {"a.go": code})
    assert graph.calls("a.go:g") == ["a.go:V.Save"]
    assert "a.go:Saver.Save" in graph.calls("a.go:f")


def test_a_type_parameter_that_accepts_anything_has_no_methods(tmp_path: Path) -> None:
    code = """
        package app
        type Cart struct{}
        func (Cart) Save() {}
        type Box[T any] struct { t T }
        func (b Box[Cart]) run() { b.t.Save() }
    """
    graph = link_module(tmp_path, {"a.go": code})
    assert graph.calls("a.go:Box.run") == []


@pytest.mark.parametrize("order", ["ab", "ba"])
@pytest.mark.parametrize("alias", ["type Hash = Alg", "type Mid = Alg\ntype Hash = Mid"])
def test_a_method_declared_on_an_alias_belongs_to_the_type(tmp_path: Path, order: str, alias: str) -> None:
    """Go spec, "Alias declarations": both names denote the same type."""
    first, second = (f"{c}.go" for c in order)
    graph = link_module(
        tmp_path,
        {
            first: f"package app\ntype Alg uint16\nconst Sha Alg = 1\n{alias}\ntype Sizer interface {{ Size() int }}\n",
            second: "package app\nfunc (h Hash) Size() int { return 0 }\nfunc (h *Hash) twice() int { return h.Size() }\n",
            "c.go": "package app\nfunc f(a Alg, h Hash) { a.Size(); h.twice(); Sha.Size() }\n",
        },
    )
    assert graph.calls("c.go:f") == [f"{second}:Hash.Size", f"{second}:Hash.twice", f"{second}:Hash.Size"]
    assert graph.calls(f"{second}:Hash.twice") == [f"{second}:Hash.Size"]
    ends = {(e.source_id, e.target_id) for e in graph.added if e.type == EdgeType.IMPLEMENTS}
    assert (f"{first}:Alg:Class", f"{first}:Sizer:Interface") in ends
    assert (f"{first}:Alg:Class", f"{second}:Hash.Size:Method") in {
        (e.source_id, e.target_id) for e in graph.added if e.type == EdgeType.DEFINES
    }


def test_a_method_declared_on_the_alias_in_one_build_and_the_type_in_another(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "a.go": "package app\ntype Alg uint16\ntype Hash = Alg\nfunc f(a Alg) { a.Size() }\n",
            "a_linux.go": "package app\nfunc (h Hash) Size() {}\n",
            "a_windows.go": "package app\nfunc (a Alg) Size() {}\n",
        },
    )
    assert graph.calls("a.go:f") == []
    assert sorted(graph.calls("a.go:f", certain=False)) == ["a_linux.go:Hash.Size", "a_windows.go:Alg.Size"]


def test_what_a_constraint_points_to(tmp_path: Path) -> None:
    code = f"""{HEAD}
        type Named interface {{ Name() string }}
        type E struct{{}}
        func (E) Name() string {{ return "" }}
        func f[X Named, K arith.Fp[X]](k K) {{ (*k).Name() }}
    """
    graph = link_module(tmp_path, {"arith/arith.go": ARITH, "a.go": code})
    assert graph.calls("a.go:f") == ["a.go:Named.Name"]


def test_a_type_parameter_of_an_interface_is_not_the_packages_type(tmp_path: Path) -> None:
    code = """
        package app
        type Cart struct{}
        func (Cart) Save() {}
        type Ptr[Cart any] interface { *Cart; Reset() }
        func f[T any, P Ptr[T]](p P) { p.Reset(); p.Save() }
    """
    graph = link_module(tmp_path, {"a.go": code})
    assert graph.calls("a.go:f") == ["a.go:Ptr.Reset"]


def test_an_embedded_generic_interface_keeps_its_arguments(tmp_path: Path) -> None:
    code = """
        package app
        type Cart struct{}
        func (Cart) Save() {}
        type Getter[T any] interface { Get() T }
        type Store[T any] interface { Getter[T]; Close() }
        func f(s Store[Cart]) { s.Get().Save() }
    """
    graph = link_module(tmp_path, {"a.go": code})
    assert sorted(graph.calls("a.go:f")) == ["a.go:Cart.Save", "a.go:Getter.Get"]


def test_what_a_method_of_a_generic_interface_returns_is_not_the_packages_type(tmp_path: Path) -> None:
    code = """
        package app
        type Cart struct{}
        func (Cart) Save() {}
        type Store[Cart any] interface { Get() Cart }
        func f(s Store[int]) { s.Get().Save() }
        func g(s Store[Cart]) { s.Get().Save() }
    """
    graph = link_module(tmp_path, {"a.go": code})
    assert graph.calls("a.go:f") == ["a.go:Store.Get"]
    assert sorted(graph.calls("a.go:g")) == ["a.go:Cart.Save", "a.go:Store.Get"]


TWO = """package app
type DoA interface{ Do() }
type DoB interface{ Do() }
type Two[A DoA, B DoB] struct { a A; b B }
"""


@pytest.mark.parametrize("field, constraint", [("a", "DoA"), ("b", "DoB")])
@pytest.mark.parametrize("receiver", ["_, _", "_, B", "A, _"])
def test_a_type_parameter_without_a_name_keeps_its_place(tmp_path: Path, receiver: str, field: str, constraint: str) -> None:
    graph = link_module(tmp_path, {"a.go": f"{TWO}func (p *Two[{receiver}]) run() {{ p.{field}.Do() }}\n"})
    assert graph.calls("a.go:Two.run") == [f"a.go:{constraint}.Do"]


def test_a_conversion_to_a_type_parameter_asks_for_no_method(tmp_path: Path) -> None:
    """Its value is of that type already: the program still compiles without the method."""
    code = """
        package app
        type Tin struct{}
        func (*Tin) Save() {}
        type Saver[E any] interface { *E; Save() }
        type Box[E any, F Saver[E]] struct { e E }
        func (b *Box[E, F]) run() { x := F(&b.e); x.Save() }
        func run[E any, F Saver[E]](e E) { _ = F(new(E)) }
        type Key interface { ~int; Save() }
        type ID int
        func (ID) Save() {}
        func as[K Key](id ID) { _ = K(id) }
    """
    graph = link_module(tmp_path, {"a.go": code})
    assert [e.target_id for e in graph.added if e.type == EdgeType.REFERENCES] == []
    assert graph.calls("a.go:Box.run") == ["a.go:Saver.Save"]


@pytest.mark.parametrize(
    "body, calls",
    [
        ("(*Box[T]).other(b, b.t).Load()", ["Box.other", "Loader.Load"]),
        ("Box[T].get(*b).Load()", ["Box.get", "Loader.Load"]),
        ("(*Pair[T, U]).left(nil).Load()", ["Loader.Load", "Pair.left"]),
        ("f := (*Pair[T, U]).left; f(nil).Load()", ["Loader.Load"]),
    ],
)
def test_a_method_of_a_generic_type_named_through_the_type(tmp_path: Path, body: str, calls: list[str]) -> None:
    code = f"""
        package app
        type Loader interface {{ Load() }}
        type Box[T Loader] struct {{ t T }}
        type Pair[K, V Loader] struct {{ k K; v V }}
        func (b *Box[T]) other(o *Box[T], t T) T {{ return t }}
        func (b Box[T]) get() T {{ return b.t }}
        func (p *Pair[K, V]) left() K {{ return p.k }}
        func run[T, U Loader](b *Box[T]) {{ {body} }}
    """
    graph = link_module(tmp_path, {"a.go": code})
    assert sorted(t.split(":")[1] for t in graph.calls("a.go:run")) == calls


def test_a_function_s_interface_names_its_type_parameter(tmp_path: Path) -> None:
    code = """
        package app
        type T struct{}
        func (T) Load() {}
        type Loader interface { Load() }
        func run[T Loader](x any) { type getter interface { Get() T }; x.(getter).Get().Load() }
    """
    graph = link_module(tmp_path, {"a.go": code})
    assert sorted(graph.calls("a.go:run")) == ["a.go:Loader.Load", "a.go:getter.Get"]


def test_a_call_on_a_type_parameter_may_run_what_fits_the_constraint(tmp_path: Path) -> None:
    code = """
        package app
        type Loader interface { Load() }
        type Tin struct{}
        func (Tin) Load() {}
        func run[T Loader](t T) { t.Load() }
    """
    graph = link_module(tmp_path, {"a.go": code})
    assert graph.calls("a.go:run") == ["a.go:Loader.Load"]
    assert graph.calls("a.go:run", certain=False) == ["a.go:Tin.Load"]
