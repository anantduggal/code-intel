"""What breaks, judged by the compiler: the edits, the Go checker and the score."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from code_intel.tests.go_fixture import link_module
from eval.oracle.breaks import Declarations, Outcome, pick, score

pytestmark = pytest.mark.measuring

pytest.importorskip("tree_sitter_go")

FILES = {
    "lib/lib.go": """
        package lib
        type Store interface{ Save(n int) }
        type Cart struct{ Items int }
        func (c *Cart) Save(n int) {}
        func Open(names ...string) *Cart { return &Cart{} }
        func Alone() int { return 1 }
    """,
    "a.go": """
        package main
        import "shop/lib"
        var shared = lib.Open()
        func main() { use(shared) }
        func use(s lib.Store) { s.Save(1) }
        func direct(c lib.Cart) { c.Save(2); c.Save(3) }
    """,
    "other.go": '//go:build other\n\npackage main\nimport "shop/lib"\nfunc more() { lib.Open() }\n',
    "lib/lib_test.go": 'package lib\nimport "testing"\nfunc TestOpen(t *testing.T) { Open("a").Save(1) }\n',
}


def _outcome(target: str, edit: str, *breaks: tuple[str, int]) -> Outcome:
    return {"id": target, "edit": edit, "breaks": [{"file": f, "line": n} for f, n in breaks]}


def test_the_score_compares_direct_links_with_the_compilers_list(tmp_path: Path) -> None:
    at = Declarations(link_module(tmp_path, FILES))
    totals, rows = score(
        at,
        ["a.go", "lib/lib.go", "lib/lib_test.go"],
        [
            _outcome(
                "lib/lib.go:Cart.Save:Method", "param", ("a.go", 4), ("a.go", 6), ("a.go", 6), ("lib/lib_test.go", 3)
            ),  # just what is linked
            _outcome("lib/lib.go:Open:Function", "param", ("a.go", 3), ("a.go", 5)),  # one is not linked, one link does not break
            {"id": "lib/lib.go:Cart:Class", "edit": "param", "skipped": "not a function", "breaks": []},
        ],
    )
    assert rows == [
        {
            "id": "lib/lib.go:Open:Function",
            "edit": "param",
            "unseen": ["a.go:use:Function"],
            "only_possible": [],
            "not_broken": ["lib/lib_test.go:TestOpen:Function"],
        }
    ]
    assert {k: v if isinstance(v, int) else (v["num"], v["den"]) for k, v in totals["all"].items()} == {
        "edits": 2,
        "skipped": 1,
        "exactly right": (1, 2),
        "breaks found": (4, 5),
        "breaks called will-break": (4, 5),
        "will-break is right": (4, 5),
    }


def test_edits_are_drawn_from_product_code_only(tmp_path: Path) -> None:
    edits = pick(Declarations(link_module(tmp_path, FILES)), 100, 0)
    assert {e["name"] for e in edits} == {"Store", "Save", "Cart", "Open", "Alone", "use", "direct", "more"}
    assert [e["edit"] for e in edits if e["name"] == "Alone"] == ["param", "type", "remove"]
    assert pick(Declarations(link_module(tmp_path, FILES)), 3, 0) == pick(Declarations(link_module(tmp_path, FILES)), 3, 0)


def test_the_go_checker_lists_every_place_that_breaks(tmp_path: Path) -> None:
    go = shutil.which("go")
    if go is None:
        pytest.skip("no Go toolchain")
    link_module(tmp_path, FILES)
    tool = Path(__file__).parents[2] / "eval/oracle/go_breaks"
    asked = [
        ("lib/lib.go", 4, "Save", "param"),
        ("lib/lib.go", 5, "Open", "type"),
        ("lib/lib.go", 2, "Save", "remove"),
        ("lib/lib.go", 3, "Cart", "remove"),
        ("lib/lib.go", 6, "Alone", "remove"),
        ("lib/lib.go", 6, "Gone", "remove"),
    ]
    edits = "\n".join(json.dumps({"id": f"{n}:{e}", "file": f, "line": line, "name": n, "edit": e}) for f, line, n, e in asked)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*.go")}
    ran = subprocess.run([go, "run", ".", str(tmp_path)], cwd=tool, input=edits, capture_output=True, text=True)
    if ran.returncode and "dial tcp" in ran.stderr:
        pytest.skip("golang.org/x/tools is not downloaded")
    assert ran.returncode == 0, ran.stderr
    files, *answers = ran.stdout.splitlines()
    assert json.loads(files) == {"files": sorted(FILES.keys() - {"other.go"})}
    found = {o["id"]: o.get("skipped") or sorted({(b["file"], b["line"]) for b in o["breaks"]}) for o in map(json.loads, answers)}
    assert found == {
        "Save:param": [("a.go", 4), ("a.go", 6), ("lib/lib_test.go", 3)],  # line 4: a *Cart is no Store any more
        "Open:type": [("lib/lib_test.go", 3)],
        "Save:remove": [("a.go", 5)],
        "Cart:remove": [("a.go", 6), ("lib/lib.go", 4), ("lib/lib.go", 5)],
        "Alone:remove": [],
        "Gone:remove": "not found",
    }
    assert {p: p.read_bytes() for p in tmp_path.rglob("*.go")} == before
