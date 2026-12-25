"""Go: a name whose declarations for different builds are different kinds of thing, and what it is in the builds of a file."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.go_fixture import link_module

pytest.importorskip("tree_sitter_go")

BASES = "package app\ntype base struct{}\nfunc (*base) Close() {}\ntype other struct{}\nfunc (*other) Close() {}\ntype closer interface{ Close() }\n"


def _calls(tmp_path: Path, linux: str, windows: str, use: str = "t.Close()", **more: str) -> dict[str, tuple[list[str], list[str]]]:
    """What a call in a file of each build, and of both, links to: certain and possible."""
    files = {"b.go": BASES, "t_linux.go": f"package app\n{linux}\n", "t_windows.go": f"package app\n{windows}\n"}
    files |= {f"{name}.go": f"package app\n{source}\n" for name, source in more.items()}
    files |= {f"u{suffix}.go": f"package app\nfunc use{suffix}(t *T) {{ {use} }}\n" for suffix in ("_linux", "_windows", "")}
    graph = link_module(tmp_path, files)
    kinds = (EdgeType.CALLS, EdgeType.REFERENCES)
    found = {}
    for suffix in ("_linux", "_windows", ""):
        out = [e for e in graph.added if e.type in kinds and e.source_id.startswith(f"u{suffix}.go:use")]
        found[suffix or "both"] = tuple(
            sorted({e.target_id.rsplit(":", 1)[0] for e in out if (e.confidence > 0.5) == sure}) for sure in (True, False)
        )
    return found


@pytest.mark.parametrize("alias", ["type T = base", "type T = *base"])
def test_an_alias_here_and_a_struct_that_embeds_the_same_type_there(tmp_path: Path, alias: str) -> None:
    found = _calls(tmp_path, alias, "type T struct{ base }", "var x T; x.Close()")
    assert found == dict.fromkeys(("_linux", "_windows", "both"), (["b.go:base.Close"], []))


def test_a_struct_that_embeds_another_type_in_each_build(tmp_path: Path) -> None:
    found = _calls(tmp_path, "type T struct{ base }", "type T struct{ other }")
    assert found["_linux"] == (["b.go:base.Close"], [])
    assert found["_windows"] == (["b.go:other.Close"], [])
    assert found["both"] == ([], ["b.go:base.Close", "b.go:other.Close"])


def test_an_interface_here_and_another_there(tmp_path: Path) -> None:
    found = _calls(tmp_path, "type T interface{ Close(); Name() string }", "type T interface{ closer }", "(*t).Close()")
    assert found["_linux"] == (["t_linux.go:T.Close"], [])
    assert found["_windows"] == (["b.go:closer.Close"], [])
    assert found["both"] == ([], ["b.go:closer.Close", "t_linux.go:T.Close"])


def test_the_plain_build_decides_between_two_interfaces(tmp_path: Path) -> None:
    files = {
        "b.go": BASES,
        "t_debug.go": "//go:build debug\n\npackage app\ntype T interface{ Close(); Name() string }\n",
        "t_plain.go": "//go:build !debug\n\npackage app\ntype T interface{ closer }\n",
        "u.go": "package app\nfunc use(t T) { t.Close() }\n",
    }
    graph = link_module(tmp_path, files)
    assert graph.calls("u.go:use") == ["b.go:closer.Close"]
    assert "t_debug.go:T.Close" in graph.calls("u.go:use", certain=False)


def test_an_interface_here_and_an_alias_of_a_struct_there(tmp_path: Path) -> None:
    found = _calls(tmp_path, "type T interface{ closer }", "type T = base", "var x T; x.Close()")
    assert found["_linux"] == (["b.go:closer.Close"], [])
    assert found["_windows"] == (["b.go:base.Close"], [])
    assert found["both"] == ([], ["b.go:base.Close", "b.go:closer.Close"])


@pytest.mark.parametrize(
    "use, more",
    [
        ("var x outer; x.Close()", "type outer struct{ T }"),
        ("run(t.Close)", "func run(f func()) {}"),
        ("for _, x := range all { x.Close() }", "var all []T"),
        ("all[0].Close()", "var all []T"),
        ("made().Close()", "func made() *T { return nil }"),
    ],
)
@pytest.mark.parametrize("linux, windows", [("type T = base", "type T = other"), ("type T struct{ base }", "type T struct{ other }")])
def test_whatever_way_the_value_comes(tmp_path: Path, linux: str, windows: str, use: str, more: str) -> None:
    found = _calls(tmp_path, linux, windows, use, more=more)
    wanted = {
        "_linux": ({"b.go:base.Close"}, set()),
        "_windows": ({"b.go:other.Close"}, set()),
        "both": (set(), {"b.go:base.Close", "b.go:other.Close"}),
    }
    for build, (sure, possible) in found.items():
        assert ({t for t in sure if "Close" in t}, set(possible)) == wanted[build], build


@pytest.mark.parametrize(
    "linux, windows, use",
    [
        ("func all() []*base { return nil }", "func all() []*other { return nil }", "for _, x := range all() { x.Close() }"),
        ("func all() map[string]*base { return nil }", "func all() map[int]*other { return nil }", "x := all(); x[k].Close()"),
        ("type S struct{ f interface{ Close() } }", "type S struct{ n int; f interface{ Close() } }", "var s S; s.f.Close()"),
        ("type S struct{ f interface{ Close() } }", "type S struct{ f *base }", "var s S; s.f.Close()"),
    ],
)
def test_what_a_value_holds_differs_per_build(tmp_path: Path, linux: str, windows: str, use: str) -> None:
    found = _calls(tmp_path, linux, windows, use, t="type T struct{}")
    here, there = ({t for t in found[b][0] if "Close" in t} for b in ("_linux", "_windows"))
    assert len(here) == len(there) == 1 and here != there
    assert {t for t in found["both"][1] if "Close" in t} == here | there
    assert not {t for t in found["both"][0] if "Close" in t}


def test_a_result_is_known_when_a_parameter_has_another_type_in_each_build(tmp_path: Path) -> None:
    files = {
        "h.go": "package app\ntype file struct{}\nfunc (*file) name() {}\ntype unix struct{}\ntype handle struct{}\n",
        "new_linux.go": "package app\nfunc open(fd unix) *file { return nil }\n",
        "new_windows.go": "package app\nfunc open(fd handle, more int) *file { return nil }\n",
        "u.go": "package app\nfunc use() { f := open(sys); f.name() }\n",
    }
    assert "h.go:file.name" in link_module(tmp_path, files).calls("u.go:use")


def test_a_type_that_embeds_itself_through_another_build(tmp_path: Path) -> None:
    found = _calls(tmp_path, "type T struct{ *S; other }\ntype S struct{ *T }", "type T struct{ base }\ntype S = T")
    assert found["_linux"] == (["b.go:other.Close"], []) and found["_windows"] == (["b.go:base.Close"], [])


def test_each_declaration_of_a_method_belongs_to_the_type_of_its_file(tmp_path: Path) -> None:
    files = {
        "w_linux.go": "package app\ntype watches struct{ n int }\nfunc (w *watches) add() {}\n",
        "w_windows.go": "package app\ntype watches struct{ m map[string]int }\nfunc (w *watches) add() {}\nfunc (w *watches) seen() {}\n",
        "r.go": "//go:build !go1.99\n\npackage app\ntype trip struct{}\nfunc (trip) Do() {}\n",
        "r_new.go": "//go:build go1.99\n\npackage app\ntype trip = watches\n",
    }
    graph = link_module(tmp_path, files)
    owners = {
        e.target_id.rsplit(":", 1)[0]: e.source_id.rsplit(":", 1)[0]
        for e in graph.added
        if e.type == EdgeType.DEFINES and e.target_id.endswith("Method")
    }
    assert owners == {
        "w_linux.go:watches.add": "w_linux.go:watches",
        "w_windows.go:watches.add": "w_windows.go:watches",
        "w_windows.go:watches.seen": "w_windows.go:watches",
        "r.go:trip.Do": "r.go:trip",
    }


def test_a_generic_type_that_is_an_interface_in_one_build(tmp_path: Path) -> None:
    box = "type box[P any] struct{ v P }\nfunc (b box[P]) Get() P { return b.v }\n"
    found = _calls(
        tmp_path,
        "type G[P any] struct{ box[P] }",
        "type G[P any] interface{ Get() P }",
        "var g G[base]; g.Get().Close()",
        box=box,
        t="type T int",
    )
    assert all("b.go:base.Close" in sure for sure, _possible in found.values())


#: Two names that each stand for the other on the other system: Go takes both files.
BY_TURNS = {
    "names": ("type X struct{}\ntype Rate X\ntype Shop Rate", "type Y struct{}\ntype Shop Y\ntype Rate Shop"),
    "aliases": ("type X struct{}\ntype Rate = X\ntype Shop = Rate", "type Y struct{}\ntype Shop = Y\ntype Rate = Shop"),
    "with a method each": (
        "type X struct{}\ntype Rate X\nfunc (Rate) Close() {}\ntype Shop Rate\nfunc (Shop) Close() {}",
        "type Y struct{}\ntype Shop Y\nfunc (Shop) Close() {}\ntype Rate Shop\nfunc (Rate) Close() {}",
    ),
    "aliases of a type with the method": (
        "type X struct{}\nfunc (X) Close() {}\ntype Rate = X\ntype Shop = Rate",
        "type Y struct{}\nfunc (Y) Close() {}\ntype Shop = Y\ntype Rate = Shop",
    ),
    "interfaces": (
        "type X interface{ Close() }\ntype Rate X\ntype Shop Rate",
        "type Y interface{ Close() }\ntype Shop Y\ntype Rate Shop",
    ),
    "three in a circle": (
        "type X struct{}\ntype Rate X\ntype Till Rate\ntype Shop Till",
        "type Y struct{}\ntype Shop Y\ntype Rate Shop\ntype Till Rate",
    ),
    "pointers": ("type X struct{}\ntype Rate *X\ntype Shop Rate", "type Y struct{}\ntype Shop *Y\ntype Rate Shop"),
    "functions": ("type X func() int\ntype Rate X\ntype Shop Rate", "type Y func() string\ntype Shop Y\ntype Rate Shop"),
    "with type arguments": (
        "type X[T any] struct{}\ntype Rate X[int]\ntype Shop Rate",
        "type Y[T any] struct{}\ntype Shop Y[int]\ntype Rate Shop",
    ),
}
USES = """package app
type closer interface{ Close() }
func same(r Rate, s Shop) (Rate, Shop) { return r, s }
func held(r Rate, s Shop) (any, bool) {
	switch any(r).(type) {
	case Shop:
	}
	return s, any(r) == any(s)
}
"""
CLOSED = "func closed(r Rate, s Shop) (closer, closer) {\n\tvar c closer = r\n\treturn c, s\n}\n"


def _links_of_uses(tmp_path: Path, files: dict[str, str]) -> set[tuple[str, str]]:
    tmp_path.mkdir()
    return {(e.source_id, e.target_id.partition(":")[2]) for e in link_module(tmp_path, files).added if e.source_id.startswith("u.go:")}


@pytest.mark.parametrize("which", BY_TURNS)
def test_two_names_that_stand_for_each_other_by_turns(tmp_path: Path, which: str) -> None:
    linux, windows = (f"package app\n{text}\n" for text in BY_TURNS[which])
    uses = {"u.go": USES + (CLOSED if "Close()" in linux else "")}
    alone = [_links_of_uses(tmp_path / at, uses | {f"t_{at}.go": text}) for at, text in (("linux", linux), ("windows", windows))]
    both = _links_of_uses(tmp_path / "both", uses | {"t_linux.go": linux, "t_windows.go": windows})
    assert both == alone[0] | alone[1]
    assert "Close()" not in linux or {target for _user, target in both if "Close" in target}


def test_a_name_whose_type_arguments_grow_from_build_to_build(tmp_path: Path) -> None:
    """Go refuses the two in one build, and takes them on two systems."""
    linux = "package app\ntype X[T any] struct{}\ntype Rate[T any] Shop[[]T]\ntype Shop[T any] X[T]\n"
    windows = "package app\ntype Y[T any] struct{}\ntype Shop[T any] Rate[[]T]\ntype Rate[T any] Y[T]\n"
    uses = "package app\nfunc same(r Rate[int], s Shop[int]) (Rate[int], any) { return r, s }\n"
    assert _links_of_uses(tmp_path / "both", {"u.go": uses, "t_linux.go": linux, "t_windows.go": windows})


def test_one_generic_type_with_other_arguments_in_each_build(tmp_path: Path) -> None:
    """Both count, though they have one name: no circle leads from one to the other."""
    base = "package app\ntype Box[T any] struct{ item T }\nfunc (Box[T]) Close() {}\ntype closer interface{ Close() }\n"
    files = {"b.go": base, "t_linux.go": "package app\ntype Rate = Box[int]\n", "t_windows.go": "package app\ntype Rate = Box[string]\n"}
    found = _links_of_uses(tmp_path / "both", files | {"u.go": "package app\nfunc closed(r Rate) closer { return r }\n"})
    assert ("u.go:closed:Function", "Box.Close:Method") in found
