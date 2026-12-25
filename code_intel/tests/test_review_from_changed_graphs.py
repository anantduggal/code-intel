"""What a build, or an update after it, once kept otherwise than a review makes it: a review that starts there says what it says alone."""

from __future__ import annotations

import os
import shutil
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.commands import cli
from code_intel.constants import EdgeType
from code_intel.db import GraphStore, UnreadableDatabase
from code_intel.freshness.revisions import resolve_graph
from code_intel.graph_diff import diff_graphs, load_graph
from code_intel.models import Edge
from code_intel.review import snapshot
from code_intel.review.snapshot import SnapshotBuilder, review_cache
from pipeline.build import POST_CALLS

GONE = None
QUESTION, UPDATE = ("--incremental", "--for-a-question"), ("--incremental",)
PADS = {f"pad/p{i}.py": f"def pad{i}():\n    return {i}\n" for i in range(12)}  # an update of many files is a whole build
BOX = "class Box:\n    def grow(self, by=0):\n        return self\n"
CRATE = "from box import Box\n\n\nclass Crate(Box):\n    def grow(self, by=0):\n        return self\n"
AREA = "class Box:\n    @property\n    def area(self):\n        return 1\n\n\ndef size(kind: type[Box]):\n    return kind.area\n"
AREA_OF_CRATE = "from box import Box\n\n\nclass Crate(Box):\n    @property\n    def area(self):\n        return 2\n"
WITH_C = 'package shop\n\n// #include "add.h"\nimport "C"\n\nfunc Add() int {\n\treturn int(C.add(1, 2))\n}\n'
USE_TS = "import { Base } from './base'\n\nexport function use(b: Base) {\n  return [1, 2].map(b.run)\n}\n"
VIEW_TS = "import { use } from './use'\n\nexport const ROWS = [use]\n"

#: The files of the first build, then edits (None: the file goes) and builds after them.
Step = Mapping[str, str | None] | tuple[str, ...]
STEPS: Mapping[str, tuple[Mapping[str, str], Sequence[Step]]] = {
    "a method that only an object of a class below runs": (
        {
            "box.py": BOX,
            "crate.py": CRATE,
            "use.py": "from box import Box\nfrom crate import Crate\n\n\ndef use(c: Crate, b: Box):\n    return c.grow(1), b.grow(2)\n",
            "run.py": "from crate import Crate\n\nif __name__ == '__main__':\n    print(Crate())\n",
        },
        [],
    ),
    "the first TypeScript after the build": (
        {"a.py": "def one():\n    return 1\n"},
        [
            {
                "price.ts": "export function price(a: number) {\n  return a\n}\n",
                "cart.ts": "import { price } from './price'\n\nexport function total() {\n  return price(1)\n}\n",
            }
        ],
    ),
    "a method that is handed on in a file that stays, three questions": (
        {
            "tsconfig.json": "{}",
            "base.ts": "export class Base {\n  run(a: number) {\n    return a\n  }\n}\n",
            "use.ts": USE_TS,
            "view.ts": VIEW_TS,
        },
        [step for n in range(3) for step in ({"view.ts": f"{VIEW_TS}// {n}\n"}, QUESTION)],
    ),
    "a property used on a class, and an override of it goes": (
        {"box.py": AREA, "crate.py": AREA_OF_CRATE},
        [{"crate.py": "from box import Box\n\n\nclass Crate(Box):\n    pass\n"}],
    ),
    "a property used on a class, and the class of an override has another base": (
        {"box.py": AREA, "crate.py": AREA_OF_CRATE},
        [{"crate.py": AREA_OF_CRATE.replace("(Box)", "")}, UPDATE],
    ),
    "the last file of a folder goes": ({"py/only/a.py": "def a():\n    return 1\n"}, [{"py/only/a.py": GONE}, ()]),
    "the last TypeScript file of a folder goes": (
        {"price.ts": "export const price = 1\n", "web/only/a.ts": "export const a = 1\n"},
        [{"web/only/a.ts": GONE}, ()],
    ),
    "C goes and comes back while Go lets go of it": (
        {
            "go.mod": "module shop\n\ngo 1.22\n",
            "a.go": WITH_C,
            "add.h": "int add(int a, int b);\n",
            "add.c": '#include "add.h"\n\nint add(int a, int b) {\n    return a + b;\n}\n',
        },
        [
            {"add.c": GONE},
            QUESTION,
            {"a.go": "package shop\n\nfunc Add() int {\n\treturn 3\n}\n"},
            QUESTION,
            {"add.c": '#include "add.h"\n\nint add(int a, int b) {\n    return a + b;\n}\n'},
            UPDATE,
        ],
    ),
    "a component in memo()": (
        {
            "package.json": '{"name": "shop", "dependencies": {"react": "19"}}',
            "Row.tsx": "import { memo } from 'react'\n\nfunction Row(props: { a: number }) {\n  return <b>{props.a}</b>\n}\nexport const MemoRow = memo(Row)\n",
        },
        [],
    ),
    "one call that may mean two methods, with an override below both": (
        {
            "shape.py": BOX,
            "crate.py": f"{CRATE.replace('from box', 'from shape')}\n\nclass Carton(Crate):\n    def grow(self, by=0):\n        return self\n",
            "use.py": "from crate import Crate\nfrom shape import Box\n\n\ndef use(x, y):\n    v = x if y else Crate()\n    return (v or Box()).grow(3)\n",
        },
        [{"pad/p1.py": f"{PADS['pad/p1.py']}\n\ndef again():\n    return pad1()\n"}, UPDATE],
    ),
}


def _build(repo, *more: str, db: Path | None = None) -> None:
    done = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db or repo.path / ".code-intel/graph.db"), *more])
    assert done.exit_code == 0, done.output


def _made(git_repo, files: Mapping[str, str]):
    repo = git_repo("shop")
    for name, text in {**PADS, **files, ".gitignore": ".code-intel/\n"}.items():
        repo.write(name, text)
    repo.commit("a shop")
    return repo


def _as_alone(path: Path, *refs: str) -> list[str]:
    """Each side as a whole build of it; what was said meanwhile."""
    said: list[str] = []
    with SnapshotBuilder(path, review_cache(path), said.append) as kept, SnapshotBuilder(path) as alone:
        before = None
        for ref in refs:
            side, whole = kept.at(ref, seed=before), alone.at(ref)
            assert [*side.graph.iter_nodes()] == [*whole.graph.iter_nodes()], (ref, said)
            assert [*side.graph.iter_edges()] == [*whole.graph.iter_edges()], (ref, said)
            before = side
    return said


def _whole_builds(said: list[str]) -> list[str]:
    return [line for line in said if line.startswith("Full review build")]


@pytest.mark.parametrize("case", STEPS)
def test_a_review_that_starts_there_has_the_graph_of_a_whole_build(git_repo, tmp_path: Path, case: str) -> None:
    files, steps = STEPS[case]
    repo = _made(git_repo, files)
    _build(repo)
    for step in steps:
        if isinstance(step, tuple):
            _build(repo, *step)
            continue
        for name, text in step.items():
            (repo.path / name).unlink() if text is GONE else repo.write(name, text)
    if steps:
        repo.commit("what came after")
    if steps and steps[-1] == UPDATE:
        _build(repo, db=tmp_path / "fresh/graph.db")
        found = diff_graphs(load_graph(repo.path / ".code-intel"), load_graph(tmp_path / "fresh"), all_columns=True)
        assert found.identical, found.to_dict(5)
    _as_alone(repo.path, "HEAD")
    repo.write("later.py", "def later():\n    return 1\n")
    repo.commit("one more file")
    _as_alone(repo.path, "HEAD~1", "HEAD")


def test_a_graph_with_the_calls_of_an_index_is_not_taken(git_repo) -> None:
    """``--scip`` adds links that a review does not have; the updates after it keep them."""
    repo = _made(git_repo, {"box.py": BOX, "crate.py": CRATE})

    def overlay(graph, _symbols, _plans):
        graph.add_edge(
            Edge("pad/p0.py:pad0:Function", "box.py:Box.grow:Method", EdgeType.CALLS, 1.0, {"call_line": 2, "resolution_tier": "scip"})
        )
        return graph

    token = POST_CALLS.set((overlay,))
    try:
        _build(repo)
    finally:
        POST_CALLS.reset(token)
    assert len(_whole_builds(_as_alone(repo.path, "HEAD"))) == 1
    shutil.rmtree(review_cache(repo.path))
    repo.write("pad/p1.py", "def pad1():\n    return 2\n")
    repo.commit("an edit")
    _build(repo, *UPDATE)
    assert len(_whole_builds(_as_alone(repo.path, "HEAD"))) == 1


def test_the_kept_graph_of_the_changed_side_is_taken_where_no_update_leads_to_it(git_repo) -> None:
    repo = _made(
        git_repo,
        {"box.py": BOX, "pyproject.toml": '[project]\nname = "shop"\nversion = "1"\n', "tests/test_box.py": "from box import Box\n"},
    )
    repo.write(
        "pyproject.toml",
        '[project]\nname = "shop"\nversion = "1"\n\n[tool.pytest.ini_options]\ntestpaths = ["pad"]\npython_files = ["p*.py"]\n',
    )
    repo.commit("other tests")
    _build(repo)
    assert len(_whole_builds(_as_alone(repo.path, "HEAD~1", "HEAD"))) == 1  # of the base, from which nothing is kept


def _without_calls(path: Path) -> None:
    """Nor the imports, which would have the file read again."""
    with sqlite3.connect(resolve_graph(path / ".code-intel/graph.db")) as graph:
        graph.execute("DELETE FROM Link WHERE type IN ('CALLS', 'IMPORTS')")
    graph.close()


RATE = {"rate.py": "def rate(a):\n    return a\n", "cart.py": "from rate import rate\n\n\ndef total():\n    return rate(1)\n"}
#: What the branch commits as a link to a folder of its own, for a review's graphs.
LINKED = {"a review's, behind a link": ".code-intel", "a review's, in a folder that is a link": ".code-intel/review-cache"}


@pytest.mark.parametrize("which", ["a build's", "a review's", *LINKED])
def test_a_graph_that_the_branch_brings_is_not_believed(git_repo, tmp_path: Path, which: str) -> None:
    """Whoever writes the change would else say what it breaks: here, that nobody calls it."""
    repo = _made(git_repo, RATE)
    if which == "a build's":
        _build(repo)
        _without_calls(repo.path)
    else:
        cache = review_cache(repo.path)
        with SnapshotBuilder(repo.path, cache) as builder:
            side = builder.at("HEAD")
        [path] = cache.glob("*.pickle")
        kept = snapshot._load(path, repo.path)
        assert kept is not None
        kept.graph.remove_edges(kept.graph.get_edges(edge_type=EdgeType.CALLS))
        snapshot._keep(kept, path)
        assert side.graph.get_edges(edge_type=EdgeType.CALLS)
    if which in LINKED:
        link, own = repo.path / LINKED[which], repo.path / "tools/kept"
        own.parent.mkdir()
        link.rename(own)
        link.symlink_to(os.path.relpath(own, link.parent))
        repo.git("add", "-f", "tools")
    repo.write("rate.py", "def rate(a, b):\n    return a * b\n")
    repo.git("add", "-f", ".code-intel", "rate.py")
    repo.git("commit", "-qm", "a rate, and a graph")
    repo.git("clone", "-q", str(repo.path), str(tmp_path / "clone"))
    said = _as_alone(tmp_path / "clone", "HEAD~1", "HEAD")
    assert len(_whole_builds(said)) == 1 and said[0].startswith("No graph kept in .code-intel/ is used"), said


@pytest.mark.parametrize("how", [QUESTION, UPDATE, ()], ids=["a question", "an update", "a whole build"])
def test_what_is_made_of_such_a_graph_is_not_believed_either(git_repo, how: tuple[str, ...]) -> None:
    """Somebody looks at the branch, edits a line, asks, and goes back: git holds nothing of the folder any more."""
    repo = _made(git_repo, RATE)
    repo.git("switch", "-qc", "side")
    repo.write("rate.py", "def rate(a, b):\n    return a * b\n")
    repo.git("commit", "-qam", "a rate")
    _build(repo)
    _without_calls(repo.path)
    repo.git("add", "-f", ".code-intel")
    repo.git("commit", "-qm", "and a graph")
    repo.write("pad/p1.py", PADS["pad/p1.py"] + "# mine\n")
    _build(repo, *how)
    repo.git("checkout", "-qf", "-")
    assert repo.git("ls-files", ".code-intel") == ""
    _as_alone(repo.path, "HEAD", "side")


@pytest.mark.parametrize(
    ("mode", "name"),
    [("100644", ".code-intel/graphs/x"), ("100644", ".Code-Intel/x"), ("120000", ".code-intel"), ("160000", ".code-intel")],
    ids=["a file in it", "in other letters", "a link", "another repository"],
)
def test_no_kept_graph_is_used_where_git_holds_the_folder(git_repo, mode: str, name: str) -> None:
    repo = _made(git_repo, {"box.py": BOX})
    _build(repo)
    assert _whole_builds(_as_alone(repo.path, "HEAD")) == []
    held = repo.git("rev-parse", "HEAD" if mode == "160000" else "HEAD:box.py").strip()
    repo.git("update-index", "--add", "--cacheinfo", f"{mode},{held},{name}")
    assert len(_whole_builds(_as_alone(repo.path, "HEAD"))) == 1


@pytest.mark.parametrize(
    "damage", ["UPDATE CodeNode SET metadata = '{'", "UPDATE CodeNode SET kind = 'Nothing'", "DELETE FROM CodeNode WHERE name = 'Box'"]
)
def test_a_damaged_graph_ends_no_review(git_repo, damage: str) -> None:
    repo = _made(git_repo, {"box.py": BOX})
    _build(repo)
    database = resolve_graph(repo.path / ".code-intel/graph.db")
    with sqlite3.connect(database) as graph:
        graph.execute(damage)
    graph.close()
    with GraphStore(database) as store, pytest.raises(UnreadableDatabase):
        store.init_db(read_only=True)
        store.read()
    assert len(_whole_builds(_as_alone(repo.path, "HEAD"))) == 1


def test_a_symbol_of_no_kind_ends_no_review(git_repo) -> None:
    """The store reads it as a text; the order of a review asks what it is."""
    repo = _made(
        git_repo, {"box.py": "class Box:\n    def __init__(self):\n        self.size = 1\n\n    def grow(self):\n        self.size = 2\n"}
    )
    _build(repo)
    with sqlite3.connect(resolve_graph(repo.path / ".code-intel/graph.db")) as graph:
        assert graph.execute("UPDATE CodeNode SET id = replace(id, ':Field', ':Fiele') WHERE kind = 'Field'").rowcount
    graph.close()
    assert len(_whole_builds(_as_alone(repo.path, "HEAD"))) == 1


@pytest.mark.parametrize("text", ["[]", '{"read_files": 3}', '{"looked_for": []}', "\udcff"])
def test_a_manifest_that_is_none_ends_no_review(git_repo, text: str) -> None:
    repo = _made(git_repo, {"box.py": BOX})
    _build(repo)
    manifest = resolve_graph(repo.path / ".code-intel/graph.db").parent / "manifest.json"
    manifest.write_bytes(text.encode(errors="surrogateescape"))
    assert len(_whole_builds(_as_alone(repo.path, "HEAD"))) == 1
