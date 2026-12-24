"""Go's fields, constants and package variables: a symbol for each, and who reads and sets them."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.graph import places_of
from code_intel.tests.go_fixture import RecordingGraph, link_module

pytest.importorskip("tree_sitter_go")

SHOP = """package shop
import "archive/tar"
const limit = 3
var rate = 2
type base struct{ n int }
type cash base
type Till struct {
	base
	count, sold int
	hook  func(int) int
	table map[string]int
	in    struct{ on bool }
	all   []func(int) int
	log   *tar.Header
}
var hooks []func(int) int
"""
READS, WRITES, REFERENCES = EdgeType.READS, EdgeType.WRITES, EdgeType.REFERENCES


def used(graph: RecordingGraph, user: str = "a.go:use:Function") -> dict[str, dict[str, object]]:
    """`reads Till.count` -> the metadata of the link."""
    verbs = {READS: "reads", REFERENCES: "reads", WRITES: "writes"}
    return {
        f"{verbs[e.type]} {e.target_id.split(':')[1]}": {**(e.metadata or {}), "sure": e.confidence}
        for e in graph.added
        if e.type in verbs and e.source_id == user and e.target_id.rsplit(":", 1)[1] in ("Field", "Constant")
    }


#: what the body of `use(t *Till, l []Till, c cash)` does with the members of the shop
DOES = {
    "a read": ("_ = t.count", {"reads Till.count"}),
    "a write": ("t.count = 4", {"writes Till.count"}),
    "one of several": ("t.count, t.sold = t.sold, limit", {"writes Till.count", "writes Till.sold", "reads Till.sold", "reads limit"}),
    "added to": ("t.count += limit", {"reads Till.count", "writes Till.count", "reads limit"}),
    "counted up": ("t.count++", {"reads Till.count", "writes Till.count"}),
    "its place given on": ("p := &t.count; _ = p", {"reads Till.count", "writes Till.count"}),
    "a field of what is embedded": ("t.n = 1", {"writes base.n"}),
    "the embedded one by its name": ("_ = t.base.n", {"reads Till.base", "reads base.n"}),
    "a type made from another": ("_ = c.n", {"reads base.n"}),
    "an entry": ('t.table["a"] = 1', {"reads Till.table", "writes Till.table"}),
    "an entry that is read": ('_ = t.table["a"]', {"reads Till.table"}),
    "inside a struct without a name": ("t.in.on = true", {"reads Till.in", "writes Till.in"}),
    "read inside one": ("_ = t.in.on", {"reads Till.in"}),
    "a function in a field": ("t.hook(1)", {"reads Till.hook"}),
    "a method of what is embedded": ("t.base.show()", {"reads Till.base"}),
    "through a list": ("l[0].count = 1", {"writes Till.count"}),
    "through a loop": ("for _, x := range l { _ = x.count }", {"reads Till.count"}),
    "a loop that sets it": ("for t.count = range 3 {}", {"writes Till.count"}),
    "in a function inside": ("func() { t.count = 1 }()", {"writes Till.count"}),
    "a literal": ("_ = Till{count: rate}", {"writes Till.count", "reads rate"}),
    "a literal by position": ("_ = base{limit}", {"writes base.n", "reads limit"}),
    "literals in a list": ("_ = []*Till{{count: 1}}", {"writes Till.count"}),
    "literals in a table": ('_ = map[string]base{"a": {1}}', {"writes base.n"}),
    "a literal in a literal": ("_ = Till{base: base{n: 1}}", {"writes Till.base", "writes base.n"}),
    "a field of what is embedded, in a literal": ("_ = Till{n: 1}", {"writes base.n"}),
    "of what a struct without a name embeds": ("var x struct{ Till }; x.count = x.n", {"writes Till.count", "reads base.n"}),
    "a struct of another type": ("_ = base(struct{ n int }{limit})", {"reads limit", "writes base.n"}),
    "no struct at all": ("_ = (*base)(nil)", set()),
    "a struct with the same fields": ("_ = cash(t.base)", {"reads Till.base"}),
    "a struct of its own type": ("_ = base(t.base)", {"reads Till.base"}),
    "a constant as a key": ("_ = map[int]int{limit: 1}", {"reads limit"}),
    "a constant as a length": ("var a [limit]int; _ = a", {"reads limit"}),
    "a function in an entry that is called": ("t.all[t.count](1)", {"reads Till.all", "reads Till.count"}),
    "one of a list in a variable": ("hooks[limit](1)", {"reads hooks", "reads limit"}),
    "a field of what another module declares": ("t.log.Name = name", {"reads Till.log"}),
    "a variable that is set": ("rate = 1", {"writes rate"}),
    "a local name that hides it": ("rate := 1; limit := rate; _ = limit", set()),
}


@pytest.mark.parametrize("name", DOES)
def test_what_a_function_does_with_the_members(tmp_path: Path, name: str) -> None:
    body, does = DOES[name]
    code = f"{SHOP}func (base) show() {{}}\nfunc use(t *Till, l []Till, c cash, name string) {{\n\t{body}\n}}\n"
    assert set(used(link_module(tmp_path, {"a.go": code}))) == does


def test_a_function_in_a_package_variable_is_read_where_it_is_called(tmp_path: Path) -> None:
    files = {"a.go": "package shop\nfunc of() {}\nvar Price = of\nfunc use() { Price() }\n"}
    assert set(used(link_module(tmp_path, files))) == {"reads Price"}


def test_a_constant_in_a_signature_or_a_type(tmp_path: Path) -> None:
    files = {"a.go": "package shop\nconst limit = 3\ntype row struct{ cells [limit]int }\nfunc use(limit [limit]int) {}\n"}
    graph = link_module(tmp_path, files)
    assert set(used(graph)) == {"reads limit"} == set(used(graph, "a.go:row:Class"))


def test_what_a_link_says(tmp_path: Path) -> None:
    code = f"{SHOP}func use(t *Till) {{\n\tt.count = 4\n\tt.count = limit + 1\n\tt.count += 2\n\tt.count = 4\n}}\n"
    link = used(link_module(tmp_path, {"a.go": code}))["writes Till.count"]
    assert link["lines"] == [18, 19, 20, 21] and link["sure"] == 1.0 and link["resolution_tier"] == "field"
    assert link["values"] == [[18, "4"], [19, "limit + 1"], [20, "t.count += 2"], [21, "4"]]


#: The body of `use(t *Till, l []Till, c cash)`, whose first line is the ninth of its file, and where each name is said to stand.
STANDS: dict[str, tuple[str, dict[str, list[list[object]]]]] = {
    "twice on a line": ("_ = t.count + t.count", {"reads Till.count": [[4, 7], [4, 17]]}),
    "behind an accent": ('_, _ = "é", t.count', {"reads Till.count": [[4, 15]]}),
    "of what is embedded": ("_ = t.base.n", {"reads Till.base": [[4, 7]], "reads base.n": [[4, 12]]}),
    "over two lines, the first with the word in a text": ('_ = pick("count").\n\t\tcount', {"reads Till.count": [[5, 2]]}),
    "a constant of the package": ("_ = limit", {"reads limit": [[4, 5]]}),
    "set and read on a line": (
        "t.count, t.sold = t.sold, 1",
        {"writes Till.count": [[4, 3]], "writes Till.sold": [[4, 12]], "reads Till.sold": [[4, 21]]},
    ),
    "a literal": ("_ = Till{count: 4}", {"writes Till.count": [[4, 10]]}),
    "a literal by position names nothing": ("_ = base{4}", {"writes base.n": [[4]]}),
    "nor does a struct of another type": ("_ = cash(struct{ n int }{4}).n", {"writes base.n": [[4]], "reads base.n": [[4, 30]]}),
    "one place sure, one possible": (
        "t.count = 1\n\t_ = &t.count",
        {"writes Till.count": [[4, 3], [5, 8, MAY_RUN]], "reads Till.count": [[5, 8]]},
    ),
}


@pytest.mark.parametrize("name", STANDS)
def test_where_the_name_stands(tmp_path: Path, name: str) -> None:
    body, places = STANDS[name]
    use = f"package shop\nfunc pick(s string) *Till {{ return nil }}\nfunc use(t *Till, l []Till, c cash) {{\n\t{body}\n}}\n"
    graph = link_module(tmp_path, {"shop.go": SHOP, "a.go": use})
    assert {what: said["places"] for what, said in used(graph).items()} == places


def test_a_name_that_is_a_field_in_one_build_and_a_method_in_another(tmp_path: Path) -> None:
    """Two links to the same word, and neither is sure."""
    files = {
        "a_linux.go": "package shop\ntype Box struct{ price func(int) int }\n",
        "a_windows.go": "package shop\ntype inner struct{}\nfunc (inner) price(n int) int { return n }\ntype Box struct{ inner }\n",
        "a.go": "package shop\nfunc use(b Box) int { return b.price(2) }\n",
    }
    graph = link_module(tmp_path, files)
    links = {
        (e.type, e.target_id.split(":")[1]): (places_of(e.metadata), e.confidence)
        for e in graph.added
        if e.source_id == "a.go:use:Function"
    }
    assert links[READS, "Box.price"][0] == [[2, 31]] == links[EdgeType.CALLS, "inner.price"][0]
    assert links[READS, "Box.price"][1] < 1 and links[EdgeType.CALLS, "inner.price"][1] < 1


@pytest.mark.parametrize(
    ("elsewhere", "sure"),
    [
        ("type Box struct{}\n", True),  # which does not compile the line
        ("type inner struct{ price int }\ntype Box struct{ inner }\n", False),
        ("type inner struct{}\nfunc (inner) price() int { return 1 }\ntype Box struct{ inner }\n", False),
        ("type Box struct{ price int }\n", False),  # two fields, one for each system
    ],
)
@pytest.mark.parametrize("user", ["a.go", "a_use_linux.go"])
def test_a_field_of_one_system_is_certain_unless_the_name_is_something_else_in_another(
    tmp_path: Path, elsewhere: str, sure: bool, user: str
) -> None:
    files = {
        "box_linux.go": "package shop\ntype Box struct{ price int }\n",
        "box_windows.go": "package shop\n" + elsewhere,
        user: "package shop\nfunc use(b Box) int { return b.price }\n",
    }
    graph = link_module(tmp_path, files)
    [link] = [e for e in graph.added if e.type == READS and e.target_id == "box_linux.go:Box.price:Field"]
    assert link.confidence == (1.0 if sure or user != "a.go" else MAY_RUN)


def test_a_stub_for_builds_without_cgo_takes_nothing_away(tmp_path: Path) -> None:
    files = {
        "box.go": "//go:build cgo\n\npackage shop\ntype Box struct{ price int }\n",
        "box_stub.go": "//go:build !cgo\n\npackage shop\ntype Box struct{}\n",
        "a.go": "package shop\nfunc use(b Box) int { return b.price }\n",
    }
    [link] = [e for e in link_module(tmp_path, files).added if e.type == READS]
    assert (link.target_id, link.confidence) == ("box.go:Box.price:Field", 1.0)


def test_a_place_that_is_given_on_may_be_set(tmp_path: Path) -> None:
    graph = used(link_module(tmp_path, {"a.go": f"{SHOP}func use(t *Till) {{ set(&t.count) }}\nfunc set(*int) {{}}\n"}))
    assert graph["writes Till.count"]["sure"] == 0.6 and graph["reads Till.count"]["sure"] == 1.0


def test_the_symbols(tmp_path: Path) -> None:
    code = 'package shop\ntype Till struct {\n\t// how many\n\tcount, sold int `json:"c"`\n\t*Base\n}\ntype Base struct{}\nconst (\n\tlow int = iota\n\thigh\n)\nvar a, b = 1, f()\n'
    graph = link_module(tmp_path, {"a.go": code})
    members = [(n, n.metadata or {}) for n in graph.iter_nodes() if n.kind in ("Field", "Constant")]
    said = {n.id: (n.start_line, metadata.get("type"), metadata.get("default")) for n, metadata in members}
    assert said == {
        "a.go:Till.count:Field": (4, "int", None),
        "a.go:Till.sold:Field": (4, "int", None),
        "a.go:Till.Base:Field": (5, "Base", None),
        "a.go:low:Constant": (9, "int", "iota"),
        "a.go:high:Constant": (10, "int", "iota"),
        "a.go:a:Constant": (12, None, "1"),
        "a.go:b:Constant": (12, None, "f()"),
    }
    defined = {(e.source_id, e.target_id) for e in graph.added if e.type == EdgeType.DEFINES}
    assert ("a.go:a.go:File", "a.go:low:Constant") in defined and not any(target.endswith(":Field") for _source, target in defined)
    count = graph.get_node("a.go:Till.count:Field")
    assert count is not None and count.source == 'count, sold int `json:"c"`'
    assert (count.metadata or {})["owner"] == "a.go:Till:Class"


def test_a_value_on_several_lines_stands_on_one(tmp_path: Path) -> None:
    code = f'{SHOP}func use(t *Till) {{\n\tt.table = map[string]int{{\n\t\t"a": 1,\n\t}}\n}}\n'
    assert used(link_module(tmp_path, {"a.go": code}))["writes Till.table"]["values"] == [[18, 'map[string]int{ "a": 1, }']]


def test_from_another_package(tmp_path: Path) -> None:
    files = {
        "a.go": 'package app\nimport "shop/till"\nfunc use(t till.Till) { t.Count = till.Limit; till.Rate = 1 }\n',
        "till/t.go": "package till\nconst Limit = 1\nvar Rate = 2\ntype Till struct{ Count int }\n",
    }
    assert set(used(link_module(tmp_path, files))) == {"writes Till.Count", "reads Limit", "writes Rate"}


def test_a_field_that_each_build_declares(tmp_path: Path) -> None:
    files = {
        "a.go": "package shop\nfunc use(t till) { t.count = 1 }\n",
        "t_linux.go": "package shop\ntype till struct{ count int }\nfunc here(t till) { t.count = 1 }\n",
        "t_windows.go": "package shop\ntype till struct{ count int64 }\n",
    }
    graph = link_module(tmp_path, files)
    writes = {(e.source_id, e.target_id, e.confidence) for e in graph.added if e.type == WRITES}
    linux, windows = "t_linux.go:till.count:Field", "t_windows.go:till.count:Field"
    assert writes == {("a.go:use:Function", linux, 0.6), ("a.go:use:Function", windows, 0.6), ("t_linux.go:here:Function", linux, 1.0)}


def test_a_constant_made_of_others_reads_them(tmp_path: Path) -> None:
    code = "package shop\nconst (\n\tlow = 1\n\thigh = low + 1\n)\nvar a = high\nvar f = func() int { low := 2; return low }\n"
    said = used(link_module(tmp_path, {"a.go": code}), "a.go:a.go:File")
    assert {what: link["lines"] for what, link in said.items()} == {"reads low": [4], "reads high": [6]}
