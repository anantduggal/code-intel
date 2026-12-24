"""Go: whoever names a type of the module has a USES_TYPE link to it."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType
from code_intel.graph import places_of
from code_intel.tests.differential import Repo, build
from code_intel.tests.go_fixture import link_module

pytest.importorskip("tree_sitter_go")

SHOP = """
    package shop
    type Cart struct{ n int }
    func (c *Cart) Add() {}
    type Item struct{}
    type Key string
    type Stock interface{ Take() }
"""


def _uses(tmp_path: Path, source: str) -> dict[str, list[str]]:
    """user -> the types it uses, for the users of a.go; the file is ``File``."""
    header = 'package app\nimport (\n"fmt"\n"shop/shop"\n. "shop/dot"\n)\ntype Own struct{}\n'
    files = {"shop/shop.go": SHOP, "dot/dot.go": "package dot\ntype Dotted struct{}\n", "a.go": header + source}
    out: dict[str, list[str]] = {}
    for e in link_module(tmp_path, files).added:
        if e.type == EdgeType.USES_TYPE and e.source_id.startswith("a.go:") and "via_interface" not in e.metadata:
            user = "File" if e.source_id.endswith(":File") else e.source_id.split(":")[1]
            out.setdefault(user, []).append(e.target_id.split(":")[1])
    return {user: sorted(types) for user, types in out.items()}


@pytest.mark.parametrize(
    "source, expected",
    [
        ("func f(c *shop.Cart, more ...shop.Item) (map[shop.Key][]Own, error) { return nil, nil }", {"f": ["Cart", "Item", "Key", "Own"]}),
        ("func f() { _ = shop.Cart{}; _ = []*Own{}; _ = Dotted{} }", {"f": ["Cart", "Dotted", "Own"]}),
        ("func f() { _ = new(shop.Cart); _ = make([]shop.Item, 1); _ = new(Own) }", {"f": ["Cart", "Item", "Own"]}),
        ("func f(v any) { _ = v.(*shop.Cart); switch v.(type) { case shop.Key, Own: } }", {"f": ["Cart", "Key", "Own"]}),
        (
            "func f(s string) { _ = shop.Key(s); _ = (*Own)(nil); _ = (*shop.Cart)(nil); _ = []shop.Item(nil) }",
            {"f": ["Cart", "Item", "Key", "Own"]},
        ),
        ('func f() { g := func(c shop.Cart) shop.Key { return "" }; _ = g }', {"f": ["Cart", "Key"]}),
        ("func f() { _ = (*shop.Cart).Add }", {"f": ["Cart"]}),
        ('func f() { var k shop.Key; const c shop.Key = "x"; _ = k }', {"f": ["Key"]}),  # once per user
        ("type Box struct { shop.Cart; items []shop.Item; f func(Own) shop.Key }", {"Box": ["Cart", "Item", "Key", "Own"]}),
        ("type S interface { shop.Stock; Put(Own) }", {"S": ["Stock", "Own"]}),
        ("type Alias = shop.Cart\ntype Named shop.Key", {"Alias": ["Cart"], "Named": ["Key"]}),
        ("var _ shop.Stock = (*Own)(nil)\nvar all = []shop.Cart{}", {"File": ["Cart", "Own", "Stock"]}),
        ("func (o *Own) M(c shop.Cart) {}", {"Own.M": ["Cart"]}),  # a method belongs to its receiver's type: no use
        ("type Tree struct{ left *Tree }", {}),  # nor does a type use itself
        # a name that means something else
        ("func f(Own int) { _ = Own }", {}),
        ("func f() { Own := 1; _ = Own; shop := 2; _ = shop }", {}),
        ("func f[Own any](o Own) { var x Own; _ = x }\ntype G[Own any] struct{ v Own }", {}),
        ("func f() { type Own struct{ c shop.Cart }; _ = Own{} }", {"f": ["Cart", "Own#2"]}),  # the function's own type
        ("func f(p struct{ Own int }) { _ = fmt.Own; _ = p.Own; _ = struct{ Own int }{Own: 1} }", {}),
    ],
)
def test_a_named_type_is_used(tmp_path: Path, source: str, expected: dict[str, list[str]]) -> None:
    assert _uses(tmp_path, source) == {user: sorted(types) for user, types in expected.items()}


def test_a_type_of_a_function_is_the_one_used_in_it(tmp_path: Path) -> None:
    source = "package app\ntype Own struct{}\nfunc f() {\n\ttype Own struct{}\n\t_ = Own{}\n}\nfunc g() { _ = Own{} }\n"
    uses = {(e.source_id, e.target_id) for e in link_module(tmp_path, {"a.go": source}).added if e.type == EdgeType.USES_TYPE}
    assert uses == {("a.go:f:Function", "a.go:Own#2:Class"), ("a.go:g:Function", "a.go:Own:Class")}


SHIPPED = """
    package ship
    import "shop/lib"

    func Send(
        first lib.Mail,
        rest []*lib.Mail,
    ) error {
        more := map[string]lib.Mail{"a": lib.Mail{}}
        return deliver(more["a"])
    }

    func deliver(m lib.Mail) error { return nil }

    type Box struct {
        in, out lib.Mail
        all     []lib.Mail
    }
"""


def test_a_type_has_one_link_from_each_user_with_every_place_that_names_it(tmp_path: Path) -> None:
    graph = link_module(tmp_path, {"lib/lib.go": "package lib\ntype Mail struct{ A int }\n", "ship/ship.go": SHIPPED})
    links = {e.source_id.split(":")[1]: e.metadata or {} for e in graph.added if e.type == EdgeType.USES_TYPE}
    assert len([e for e in graph.added if e.type == EdgeType.USES_TYPE]) == 3
    assert {user: places_of(said) for user, said in links.items()} == {
        "Send": [[5, 14], [6, 16], [8, 27], [8, 41]],
        "deliver": [[12, 19]],
        "Box": [[15, 16], [16, 18]],
    }
    assert "places" not in links["deliver"], "one place is said by `call_at`"


def test_who_uses_a_type_is_told_with_every_line(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    for path, source in {"go.mod": "module shop\n\ngo 1.24\n", "lib/lib.go": "package lib\n\ntype Mail struct{ A int }\n"}.items():
        repo.write(path, source)
    repo.write("ship/ship.go", textwrap.dedent(SHIPPED).lstrip())
    repo.commit("ship")
    db = repo.path / ".code-intel" / "graph.db"
    build(repo.path, db, incremental=False)
    asked = CliRunner().invoke(cli, ["callers", "Mail", "--json", "--db", str(db), "--repo", str(repo.path)], catch_exceptions=False)
    told = {row["name"]: row["called_at"] for row in json.loads(asked.stdout)["references"] if row["via"] == "USES_TYPE"}
    assert told == {"Send": [[5, 14], [6, 16], [8, 27], [8, 41]], "deliver": [[12, 19]], "Box": [[15, 16], [16, 18]]}


def test_the_link_says_where_the_type_is_named(tmp_path: Path) -> None:
    source = (
        "package app\ntype Own struct{}\nfunc f(o Own) {}\nfunc g() (o Own) { return }\nfunc h() { _ = Own{} }\ntype B struct{ o Own }\n"
    )
    links = [e for e in link_module(tmp_path, {"a.go": source}).added if e.type == EdgeType.USES_TYPE]
    assert {e.source_id.split(":")[1]: (e.metadata or {})["context"] for e in links} == {
        "f": "param",
        "g": "return",
        "h": "body",
        "B": "type",
    }
    assert all(e.confidence == 1.0 for e in links)


def test_only_the_type_a_name_means_is_used(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "api/api.go": "package api\ntype Message struct{}\n",
            "a.go": """
            package app
            import (
                "net/url"
                "shop/api"
            )
            type Message struct{}
            type picture struct{}
            type item struct{ picture int }
            func own() {
                type url struct{}
                _ = url{}
            }
            func use(m api.Message, i item) []*api.Message {
                _ = i.picture
                _ = &api.Message{}
                _ = url.User("a")
                return nil
            }
        """,
        },
    )
    used = {(e.source_id.rsplit(":", 1)[0], e.target_id.rsplit(":", 1)[0]) for e in graph.added if e.type == EdgeType.USES_TYPE}
    assert used == {("a.go:own", "a.go:url"), ("a.go:use", "api/api.go:Message"), ("a.go:use", "a.go:item")}


def test_a_type_of_undecided_builds_is_used_in_each(tmp_path: Path) -> None:
    graph = link_module(
        tmp_path,
        {
            "a_windows.go": "package app\ntype Map struct{}\nfunc open() *Map { return nil }\n",
            "b.go": "//go:build !windows\n\npackage app\ntype Map struct{}\nfunc open() *Map { return nil }\n",
            "c.go": "package app\ntype table struct{ m *Map }\n",
        },
    )
    used = sorted((e.source_id, e.target_id, e.confidence) for e in graph.added if e.type == EdgeType.USES_TYPE)
    assert used == [
        ("a_windows.go:open:Function", "a_windows.go:Map:Class", 1.0),
        ("b.go:open:Function", "b.go:Map:Class", 1.0),
        ("c.go:table:Class", "a_windows.go:Map:Class", 0.5),
        ("c.go:table:Class", "b.go:Map:Class", 0.5),
    ]


def test_the_variable_of_a_type_switch_is_no_type(tmp_path: Path) -> None:
    source = "package app\ntype decoder interface{ Next() }\nfunc f(x any) { switch decoder := x.(type) { case int: _ = decoder } }\n"
    assert not [e for e in link_module(tmp_path, {"a.go": source}).added if e.type == EdgeType.USES_TYPE]
