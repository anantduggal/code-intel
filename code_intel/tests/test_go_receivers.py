"""Go: a method call links through the type of what it is called on, wherever that type is written."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.tests.go_fixture import link_module

pytest.importorskip("tree_sitter_go")

STORE = """
    package store

    import "os"

    type DB struct{ Log *Logger }
    func (d *DB) Save() {}
    func Open() *DB { return nil }

    type Logger struct{}
    func (l *Logger) Print() {}

    var Main = Open()
    var Second, Err = Open(), os.ErrClosed
    var Typed, Other *DB
    var All []*DB
    var (
        Literal = &DB{}
        Copy    = Main
        Log     = Main.Log
        Loop    = Loop2
        Loop2   = Loop
        Out     = os.Stdout
    )
"""


def _use(tmp_path: Path, body: str, head: str = 'import "shop/store"') -> list[str]:
    use = f"package shop\n{head}\nvar db = store.Open()\nfunc use(ds []*store.DB) {{\n{body}\n}}\n"
    calls = link_module(tmp_path, {"store/store.go": STORE, "use.go": use}).calls("use.go:use")
    return [c.removeprefix("store/store.go:") for c in calls]


@pytest.mark.parametrize(
    "body, expected",
    [
        ("db.Save()", ["DB.Save"]),  # of this package, from a call into another one
        ("store.Main.Save()", ["DB.Save"]),
        ("store.Typed.Save(); store.Other.Save()", ["DB.Save", "DB.Save"]),
        ("store.Literal.Save()", ["DB.Save"]),
        ("store.Second.Save()", ["DB.Save"]),
        ("store.Copy.Save()", ["DB.Save"]),  # a variable set from another one
        ("store.Log.Print(); store.Main.Log.Print()", ["Logger.Print", "Logger.Print"]),
        ("store.All[0].Save()", ["DB.Save"]),
        ("for _, d := range store.All { d.Save() }", ["DB.Save"]),
        ("d := store.Main; d.Save()", ["DB.Save"]),
        ("{ db := 1; db.Save() }\ndb.Save()", ["DB.Save"]),  # a local hides it
        ("store.Err.Save(); store.Out.Save(); store.Loop.Save()", []),  # no type to read
    ],
)
def test_a_package_variable_has_a_type(tmp_path: Path, body: str, expected: list[str]) -> None:
    assert _use(tmp_path, body) == expected


def test_a_dot_imported_variable_has_a_type(tmp_path: Path) -> None:
    assert _use(tmp_path, "Main.Save()", 'import (\n. "shop/store"\n"shop/store"\n)') == ["DB.Save"]


GROUP = """
    package shop
    import "shop/store"
    type Group struct{}
    func (g *Group) Sub() *Group { return g }
    type Engine struct{ Group }
    type Outer struct{ *Engine }
    type Router interface{ Mounter }
    type Mounter interface{ Mount() *Group }
    func use(e *Engine, o Outer, r Router) {
        g := e.Sub()
        g.Sub()
        o.Sub().Sub()
        r.Mount().Sub()
        _ = store.Main
    }
"""


def test_the_result_of_a_promoted_method_has_a_type(tmp_path: Path) -> None:
    calls = link_module(tmp_path, {"store/store.go": STORE, "a.go": GROUP}).calls("a.go:use")
    assert calls == ["a.go:Group.Sub"] * 5 + ["a.go:Mounter.Mount"]


@pytest.mark.parametrize(
    "body, expected",
    [
        ("d := store.DB(ds[0]); d.Save()", ["DB.Save"]),
        ("(*store.DB)(nil).Save()", ["DB.Save"]),
        ("w := Mine(ds[0]); w.Run()", ["use.go:Mine.Run"]),
        ("(*Mine)(nil).Run(); (Mine)(ds[0]).Run()", ["use.go:Mine.Run", "use.go:Mine.Run"]),
        ("{ Mine := func(x any) int { return 0 }; w := Mine(1); w.Run() }", []),  # a local function, not the type
    ],
)
def test_a_conversion_has_the_type_it_converts_to(tmp_path: Path, body: str, expected: list[str]) -> None:
    assert _use(tmp_path, body, 'import "shop/store"\ntype Mine store.DB\nfunc (m *Mine) Run() {}') == expected


@pytest.mark.parametrize(
    "value",
    [
        "a.one[d.at][d.at]",
        "d.in.one[d.at][d.at]",
        "one[d.at][d.at]",
        "a.all[d.at][d.key][d.at]",
        "a.made[d.at](1)",
        "a.made[n](1)",
        "made[n](1)",
        "d.in.made[d.at](1)",
        "a.made[d.at](n)",
        "a.pairs[d.at](n, d.key)",
        "tree[0]",
    ],
)
def test_a_value_out_of_a_list_by_what_is_no_number(tmp_path: Path, value: str) -> None:
    """The grammar reads `a.one[d.at][d.at]` as a type with type arguments, and `a.made[n](1)` as a conversion to one."""
    code = f"""
        package app
        type Route struct{{}}
        func (*Route) match() bool {{ return true }}
        type D struct{{ at int; key string; in *App }}
        type App struct{{ one [][]*Route; all []map[string][]*Route; made []func(int) *Route; pairs []func(int, string) *Route }}
        func f(a *App, d *D, one [][]*Route, made []func(int) *Route, n int) bool {{
            tree, ok := a.all[d.at][d.key]
            return ok && {value}.match()
        }}
    """
    assert link_module(tmp_path, {"f.go": code}).calls("f.go:f") == ["f.go:Route.match"]
