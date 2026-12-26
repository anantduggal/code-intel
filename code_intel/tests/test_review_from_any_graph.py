"""Who has built the graph pays for a review only what differs from it: a review starts from whichever graph is kept for the repository."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.commands import cli
from code_intel.constants import EdgeType
from code_intel.graph_diff import diff_graphs
from code_intel.review import snapshot
from code_intel.review.snapshot import WORKTREE, SnapshotBuilder, review_cache

FILES = {
    "price.py": "def price(item):\n    return item\n",
    "cart.py": "from price import price\n\n\ndef total(a, b):\n    return price(a) + price(b)\n",
    "web/price.ts": "export function price(item: number): number {\n  return item\n}\n",
    "web/cart.ts": "import { price } from './price'\n\nexport function total(a: number, b: number): number {\n  return price(a) + price(b)\n}\n",
    "go.mod": "module shop\n\ngo 1.22\n",
    "shop/price.go": "package shop\n\nfunc Price(item int) int {\n\treturn item\n}\n",
    "shop/cart.go": "package shop\n\nfunc Total(a, b int) int {\n\treturn Price(a) + Price(b)\n}\n",
    "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": "pub mod cart;\npub mod price;\n",
    "src/price.rs": "pub fn price(item: i64) -> i64 {\n    item\n}\n",
    "src/cart.rs": "use crate::price::price;\n\npub fn total(a: i64, b: i64) -> i64 {\n    price(a) + price(b)\n}\n",
}
#: Each as one more user of the price, in a language of its own
EDITS = [
    ("cart.py", "\n\ndef one(a):\n    return price(a)\n"),
    ("web/cart.ts", "\nexport function one(a: number): number {\n  return price(a)\n}\n"),
    ("shop/cart.go", "\nfunc One(a int) int {\n\treturn Price(a)\n}\n"),
    ("src/cart.rs", "\npub fn one(a: i64) -> i64 {\n    price(a)\n}\n"),
]


def _build(repo, *more: str) -> None:
    done = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(repo.path / ".code-intel/graph.db"), *more])
    assert done.exit_code == 0, done.output


@pytest.fixture
def shop(git_repo):
    repo = git_repo("shop")
    for name, text in {**FILES, ".gitignore": ".code-intel/\n"}.items():
        repo.write(name, text)
    repo.commit("a shop")
    return repo


def _first_review(repo, base: str, head: str) -> list[str]:
    """Both sides of a review, each as a whole build of it; what it said meanwhile."""
    said: list[str] = []
    with SnapshotBuilder(repo.path, review_cache(repo.path), said.append) as kept, SnapshotBuilder(repo.path) as alone:
        before = kept.at(base)
        for side in (before, kept.at(head, seed=before)):
            whole = alone.at(side.ref)
            assert [n.id for n in side.graph.iter_nodes()] == [n.id for n in whole.graph.iter_nodes()], side.ref
            assert [*side.graph.iter_edges()] == [*whole.graph.iter_edges()], side.ref
            found = diff_graphs(_stored(side.graph), _stored(whole.graph), all_columns=True)
            assert found.identical, (side.ref, found.to_dict(5))
    return said


def _stored(graph):
    graph.normalize_for_storage()
    return graph


def _whole_builds(said: list[str]) -> list[str]:
    return [line for line in said if line.startswith("Full review build")]


def test_a_first_review_after_a_build_and_two_questions_builds_nothing_whole(shop) -> None:
    _build(shop)
    for name, more in EDITS[:2]:
        shop.write(name, FILES[name] + more)
        _build(shop, "--incremental", "--for-a-question")  # as a question does before it answers
    shop.write("notes.py", "from price import price\n\n\ndef note():\n    return price(0)\n")  # nobody has added it to git
    _build(shop, "--incremental", "--for-a-question")
    shop.git("add", *(name for name, _ in EDITS[:2]))
    shop.git("commit", "-qm", "two more users")
    assert _whole_builds(_first_review(shop, "HEAD~1", "HEAD")) == []


def test_a_build_on_the_branch_alone_serves_the_base(shop) -> None:
    for name, more in EDITS:
        shop.write(name, FILES[name] + more)
    shop.write("late.py", "from price import price\n\n\ndef late():\n    return price(0)\n")
    shop.commit("on the branch")
    _build(shop)
    said = _first_review(shop, "HEAD~1", "HEAD")
    assert _whole_builds(said) == [], said


def test_the_graph_of_the_base_itself_is_taken_as_it_is(shop) -> None:
    _build(shop)
    shop.write(EDITS[0][0], FILES[EDITS[0][0]] + EDITS[0][1])
    shop.commit("one more user")
    said = _first_review(shop, "HEAD~1", "HEAD")
    assert _whole_builds(said) == [] and any(line.startswith("Review graph taken from ") for line in said), said


def test_open_edits_are_reviewed_from_the_built_graph(shop) -> None:
    _build(shop)
    shop.write(EDITS[2][0], FILES[EDITS[2][0]] + EDITS[2][1])
    assert _whole_builds(_first_review(shop, "HEAD", WORKTREE)) == []


@pytest.mark.parametrize("hidden", [False, True], ids=["all files are open", "one is hidden from git, so they are copied"])
def test_what_somebody_saves_while_the_open_files_are_taken_is_in_the_graph(shop, monkeypatch: pytest.MonkeyPatch, hidden: bool) -> None:
    if hidden:
        shop.git("update-index", "--skip-worktree", "price.py")
    name = "hidden_files" if hidden else "tracked_worktree"
    asked = getattr(snapshot, name)

    def and_one_more(repo: Path) -> object:
        shop.write(EDITS[0][0], FILES[EDITS[0][0]] + EDITS[0][1])
        return asked(repo)

    with SnapshotBuilder(shop.path) as builder:
        before = builder.at("HEAD")
        monkeypatch.setattr(snapshot, name, and_one_more)
        assert "cart.py:one:Function" in {node.id for node in builder.at(WORKTREE, seed=before).graph.iter_nodes()}


def test_what_somebody_takes_back_after_the_open_files_are_kept_is_in_the_graph(shop) -> None:
    """The text that is reviewed has the edit, and the graph said that there is no such function."""
    shop.write(EDITS[0][0], FILES[EDITS[0][0]] + EDITS[0][1])
    shop.write("notes.py", "from price import price\n\n\ndef note():\n    return price(0)\n")
    with SnapshotBuilder(shop.path) as builder:
        builder.keep_open_files()
        shop.write(EDITS[0][0], FILES[EDITS[0][0]])
        (shop.path / "notes.py").unlink()
        after = builder.at(WORKTREE, seed=builder.at("HEAD"))
        assert {"cart.py:one:Function", "notes.py:note:Function"} <= {node.id for node in after.graph.iter_nodes()}
        assert "def one" in "\n".join(after.lines(EDITS[0][0]))


def test_a_copy_of_the_open_files_differs_in_what_was_edited_alone(shop, tmp_path: Path) -> None:
    """Not in every file: it is a copy of its own, without the right to be run."""
    shop.write("run.py", "from price import price\n\nprint(price(1))\n")
    (shop.path / "run.py").chmod(0o755)
    shop.commit("one that can be run")
    shop.write(EDITS[0][0], FILES[EDITS[0][0]] + EDITS[0][1])
    shop.write("notes.py", "NOTES = 1\n")
    index = (shop.path / ".git/index").read_bytes()
    there = snapshot.lay_out(shop.path, tmp_path / "copy")
    shop.write(EDITS[0][0], FILES[EDITS[0][0]])
    shop.write(EDITS[1][0], FILES[EDITS[1][0]] + EDITS[1][1])
    assert snapshot.differing(shop.path, "HEAD", WORKTREE, there) == {"cart.py", "notes.py"}
    assert snapshot.differing(shop.path, "HEAD", WORKTREE) == {"web/cart.ts", "notes.py"}
    assert (shop.path / ".git/index").read_bytes() == index


def test_a_graph_of_other_settings_is_not_taken(shop) -> None:
    _build(shop, "--exclude", "shop/")
    assert len(_whole_builds(_first_review(shop, "HEAD", "HEAD"))) == 1


def test_a_project_in_one_language_is_no_other_case(git_repo) -> None:
    """Nothing in it is TypeScript, which a build notes of its graph; the change brings the first."""
    repo = git_repo("one")
    for name in ("price.py", "cart.py"):
        repo.write(name, FILES[name])
    repo.write(".gitignore", ".code-intel/\n")
    repo.commit("a shop")
    _build(repo)
    repo.write(EDITS[0][0], FILES[EDITS[0][0]] + EDITS[0][1])
    repo.commit("one more user")
    assert _whole_builds(_first_review(repo, "HEAD~1", "HEAD")) == []
    repo.write("web/price.ts", FILES["web/price.ts"])
    repo.commit("the first TypeScript")
    _first_review(repo, "HEAD~1", "HEAD")


BASES = {
    "Python": {"shop.py": "class Zebra: ...\n\n\nclass Apple: ...\n\n\nclass Shop(Zebra, Apple): ...\n"},
    "Python, by another name": {
        "fruit.py": "class Zebra: ...\n\n\nclass Apple: ...\n",
        "shop.py": "from fruit import Apple as B, Zebra as A\n\n\nclass Shop(A, B): ...\n",
    },
    "TypeScript": {
        "shop.ts": "interface Zebra { z(): void }\ninterface Apple { a(): void }\nexport interface Shop extends Zebra, Apple { s(): void }\n"
    },
    "C++": {"shop.cpp": "struct Zebra { int z; };\nstruct Apple { int a; };\nstruct Shop : Zebra, Apple { int s; };\n"},
    "Rust": {
        "Cargo.toml": FILES["Cargo.toml"],
        "src/lib.rs": "pub trait Zebra {}\npub trait Apple {}\npub trait Shop: Zebra + Apple {}\n",
    },
}


@pytest.mark.parametrize("language", BASES)
def test_the_bases_of_a_class_stand_as_it_names_them(git_repo, language: str) -> None:
    """Python looks for a method in the first base first, and a review follows it."""
    repo = git_repo("bases")
    for name, text in {**BASES[language], ".gitignore": ".code-intel/\n"}.items():
        repo.write(name, text)
    repo.commit("a shop")
    _build(repo)
    said: list[str] = []
    with SnapshotBuilder(repo.path, review_cache(repo.path), said.append) as kept, SnapshotBuilder(repo.path) as alone:
        for side in (kept.at("HEAD"), alone.at("HEAD")):
            assert [e.target_id.rsplit(":", 2)[1] for e in side.graph.get_edges(edge_type=EdgeType.EXTENDS)] == ["Zebra", "Apple"]
    assert _whole_builds(said) == [], said
