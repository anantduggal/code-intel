"""A question for a name opens only the files that hold it, and finds in them what a search of all files finds."""

from __future__ import annotations

import re
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Iterable, Sequence
from contextlib import closing
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.db import GraphStore
from code_intel.freshness import refresh
from code_intel.freshness.made_here import MadeHere, digests_of
from code_intel.freshness.revisions import resolve_graph
from code_intel.skills import sites, source, words
from code_intel.skills.sites import NO_MOUNTS, find_sites_of_each
from code_intel.skills.words import Directory, files_that_can_hold
from code_intel.tests.differential import Repo, build, stored_db_diff
from pipeline import file_state, name_cascade

FILES = {
    "lib.py": "def price(x):\n    return x\n\n\nclass Cart:\n    def total(self):\n        return price(1)\n",
    "use.py": "from lib import Cart, price\n\n\ndef pay(cart: Cart):\n    return cart.total() + price(2)\n",
    "shop.ts": "export function addItem(x: number) { return x }\nexport const $state = addItem(1)\nconst a$total = 1\n",
    "page.ts": "import { addItem } from './shop'\nexport function page() { return addItem(2) }\nconst state = 1\n",
    "go.mod": "module shop\n\ngo 1.22\n",
    "shop.go": "package shop\n\nfunc Weigh(x int) int { return x }\n\nfunc load() int { return Weigh(1) }\n",
    "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\n',
    "src/lib.rs": "pub fn haul(x: i32) -> i32 { x }\npub fn van() -> i32 { haul(1) }\n",
    "README.md": "Ask `price` and addItem, then Weigh; haul is für später: größe.\n",
    "conf.yaml": "run: lib:price\n",
    "notes.txt": "nothing here but _ and $\n",
    "größe.py": "def größe():\n    return 1\n\n\ndef misst():\n    return größe()\n",
    "bild.bin": "price\0\1\2",
    "quiet.py": "globals()['quiet'] = int\n",
    "quiet.pyi": "def quiet() -> int: ...\n",
    **{f"other/f{n}.py": f"def alone{n}():\n    return {n}\n" for n in range(30)},
}
NAMES = (
    "price",
    "total",
    "Cart",
    "pay",
    "addItem",
    "$state",
    "state",
    "page",
    "Weigh",
    "load",
    "haul",
    "van",
    "größe",
    "misst",
    "alone7",
    "nowhere",
    "x",
    "_",
)
# Outside TypeScript a lone $ has no index word, so all files are candidates for the text search.
SEARCH_NAMES = (*NAMES, "$")

Edit = Callable[[Repo], None]


def _git(repo: Repo, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=repo.path, check=True, capture_output=True)


def _db(repo: Repo) -> Path:
    return repo.path / ".code-intel" / "graph.db"


def _rows(change: str) -> Edit:
    """Something in the directory itself."""

    def edit(repo: Repo) -> None:
        db = resolve_graph(_db(repo))
        with closing(sqlite3.connect(db)) as graph, graph:
            assert graph.execute(change).rowcount
        # An update must read these rows. Otherwise it rejects the edited database and uses an older graph or rebuilds.
        MadeHere(repo.path).note_build(db.parent.name, digests_of(db.parent))

    return edit


def _branch(repo: Repo) -> None:
    _git(repo, "checkout", "-q", "-b", "other")
    repo.write("use.py", "def pay():\n    return 'price'\n")
    repo.write("branch.py", "from lib import price\n\nprice(3)\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "other")


#: What can happen to the files after the graph was built, and to the directory.
CHANGES: dict[str, Edit] = {
    "nothing": lambda repo: None,
    "an edit that is not committed": lambda repo: repo.write("other/f3.py", "from lib import price\n\nprice(4)\n"),
    "an edit in a file that no build reads": lambda repo: repo.write("notes.txt", "ask price and Weigh\n"),
    "an edit in a stub": lambda repo: repo.write("quiet.pyi", "from lib import price\n\ndef quiet() -> price: ...\n"),
    "a new file": lambda repo: repo.write("new.py", "from lib import price\n\nprice(5)\n"),
    "a new text": lambda repo: repo.write("docs/new.md", "price\n"),
    "a file gone": lambda repo: (repo.path / "use.py").unlink(),
    "a file renamed": lambda repo: _git(repo, "mv", "use.py", "used.py"),
    "another branch": _branch,
    "a directory without rows": _rows("DELETE FROM FileWords"),
    "a row that is missing": _rows("DELETE FROM FileWords WHERE path = 'use.py'"),
    "rows that are cut off": _rows("UPDATE FileWords SET words = substr(words, 1, length(words) - 3)"),
    "rows of another way to count": _rows("UPDATE FileWords SET cut = 'an older one'"),
}


def _in_all_files(root: Path, name: str) -> set[tuple[str, int, int]]:
    """Each place of the word in the texts of the project, by a search that knows nothing of ours."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=root, check=True, capture_output=True
    )
    found = set()
    for path in {p for p in listed.stdout.decode().split("\0") if p and (root / p).is_file()}:
        data = (root / path).read_bytes()
        letter = r"[\w$]" if path.endswith(".ts") else r"\w"
        if b"\0" not in data:
            for number, line in enumerate(data.decode().split("\n"), 1):
                found |= {(path, number, m.start()) for m in re.finditer(rf"(?<!{letter}){re.escape(name)}(?!{letter})", line)}
    return found


def _places(repo: Repo, names: Iterable[str]) -> dict[str, set[tuple[str, int, int]]]:
    with GraphStore(resolve_graph(_db(repo))) as store:
        store.init_db(read_only=True)
        holding, unknown, _ = files_that_can_hold(store, repo.path, NO_MOUNTS, set(names))
        found = source.search(repo.path, sorted(names), sorted(unknown.union(*holding.values())))
    return {name: {(m.path, m.line, m.col) for m in found if m.name == name} for name in names}


@pytest.fixture()
def repo(tmp_path: Path) -> Repo:
    made = Repo(tmp_path / "repo")
    for path, text in FILES.items():
        made.write(path, text)
    made.commit("shop")
    return made


@pytest.mark.parametrize("update", [False, True], ids=["the last graph", "after an update"])
@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES)
def test_the_same_places_as_in_all_files(repo: Repo, monkeypatch: pytest.MonkeyPatch, change: Edit, update: bool) -> None:
    monkeypatch.setattr(file_state, "CLOCK_TICK_NS", 0)  # else a file written this very second is always read again
    build(repo.path, _db(repo), incremental=False)
    change(repo)
    if update:
        build(repo.path, _db(repo), incremental=True)
    assert _places(repo, SEARCH_NAMES) == {name: _in_all_files(repo.path, name) for name in SEARCH_NAMES}


@pytest.mark.parametrize("update", [False, True], ids=["by a build", "by an update"])
def test_a_file_that_could_not_be_read_once_is_looked_at(repo: Repo, monkeypatch: pytest.MonkeyPatch, update: bool) -> None:
    """Too many files were open, or a network disk was away: the file is as it was, and nobody will edit it to have it read again."""
    monkeypatch.setattr(file_state, "CLOCK_TICK_NS", 0)
    build(repo.path, _db(repo), incremental=False)
    with monkeypatch.context() as away:
        read = source._read
        away.setattr(source, "_read", lambda path: None if path.endswith("/use.py") else read(path))
        if update:
            _rows("DELETE FROM FileWords")(repo)
            repo.write("other/f3.py", "x = 1\n")
        build(repo.path, _db(repo), incremental=update)
    assert _places(repo, NAMES) == {name: _in_all_files(repo.path, name) for name in NAMES}


def test_only_the_files_that_hold_the_name_are_opened(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_state, "CLOCK_TICK_NS", 0)
    build(repo.path, _db(repo), incremental=False)
    opened, read = list[str](), source._read
    monkeypatch.setattr(source, "_read", lambda path: opened.append(Path(path).relative_to(repo.path).as_posix()) or read(path))
    _places(repo, ["price"])
    assert sorted(opened) == ["README.md", "conf.yaml", "lib.py", "use.py"]
    opened.clear()
    repo.write("other/f3.py", "price = 1\n")
    repo.write("other/f4.py", "x = 1\n")
    _places(repo, ["price"])
    assert sorted(opened) == ["README.md", "conf.yaml", "lib.py", "other/f3.py", "other/f4.py", "use.py"]
    build(repo.path, _db(repo), incremental=True)
    opened.clear()
    _places(repo, ["price"])
    assert "other/f4.py" not in opened and "other/f3.py" in opened


def test_names_asked_for_together_have_the_files_that_each_has_alone(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_state, "CLOCK_TICK_NS", 0)
    build(repo.path, _db(repo), incremental=False)

    def holding(names: Iterable[str]) -> dict[str, set[str]]:
        with GraphStore(resolve_graph(_db(repo))) as store:
            store.init_db(read_only=True)
            return files_that_can_hold(store, repo.path, NO_MOUNTS, {*names})[0]

    together = holding(SEARCH_NAMES)
    assert together == {name: holding([name])[name] for name in SEARCH_NAMES} and together["price"] and together["$"]


def test_impact_looks_for_a_name_only_in_the_code_that_has_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its answer tells the lines without a link of a symbol and of its users. No line of docs is one, and `callers` counts those."""
    monkeypatch.setattr(file_state, "CLOCK_TICK_NS", 0)
    shop = Repo(tmp_path / "shop")
    for path, text in {
        "shop.py": "def price():\n    return 1\n",
        "till.py": "import shop\n\n\ndef total():\n    return shop.price()\n",
        "by_price.py": "def of(x):\n    return x.price\n",
        "by_total.py": "def of(x):\n    return x.total\n",
        "neither.py": "def other(x): return x.value\n",
        "README.md": "Ask price, then total.\n",
    }.items():
        shop.write(path, text)
    shop.commit("shop")
    build(shop.path, _db(shop), incremental=False)
    looked, search = set[tuple[str, str]](), source.search

    def counted(
        root: Path, names: Iterable[str], files: Iterable[str], *, if_changed: tuple[list[int], Sequence[str]] | None = None
    ) -> list[source.Match]:
        looked.update((path, name) for path in files for name in names)
        return search(root, [*names], files, if_changed=if_changed)

    def asked(command: str) -> str:
        looked.clear()
        told = CliRunner().invoke(cli, [command, "price", "--db", str(_db(shop)), "--repo", str(shop.path)], catch_exceptions=False)
        assert told.exit_code == 0, told.output
        return told.output

    monkeypatch.setattr(sites, "search", counted)
    told = asked("impact")
    assert "by_price.py: 2" in told and "by_total.py: 2" in told and "README.md" not in told
    assert looked == {("shop.py", "price"), ("till.py", "price"), ("till.py", "total"), ("by_price.py", "price"), ("by_total.py", "total")}
    assert "README.md: 1" in asked("callers") and ("README.md", "price") in looked

    read = source._read_with_stamp

    def edit_before_read(path: str) -> tuple[bytes | None, list[int] | None]:
        if path == str(shop.path / "by_price.py"):
            shop.write("by_price.py", "def of(x):\n    return x.price\n\ndef more(x):\n    return x.total\n")
        return read(path)

    with monkeypatch.context() as during:
        during.setattr(source, "_read_with_stamp", edit_before_read)
        assert "by_price.py: 5" in asked("impact")

    shop.write("neither.py", "def other(x): return x.total\n")
    told = asked("impact")
    assert "by_price.py: 5" in told and "neither.py: 1" in told


def test_an_update_cuts_only_the_changed_files_into_words(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_state, "CLOCK_TICK_NS", 0)
    build(repo.path, _db(repo), incremental=False)
    cut, words_of = list[bytes](), words.words_of
    monkeypatch.setattr(words, "words_of", lambda data, path: cut.append(data) or words_of(data, path))
    repo.write("other/f3.py", "price = 1\n")
    build(repo.path, _db(repo), incremental=True)
    assert cut == [b"price = 1\n"]


@pytest.mark.parametrize("known", [True, False], ids=["with the directory", "without"])
def test_an_update_reads_only_the_files_that_can_say_a_name_that_changed(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, known: bool
) -> None:
    """A name that a file defines anew can mean something else in every file that says it."""
    monkeypatch.setattr(file_state, "CLOCK_TICK_NS", 0)
    repo.write("says.py", "import lib\n\n\ndef ask(box):\n    return alone7() + box.height\n")
    build(repo.path, _db(repo), incremental=False)
    if not known:
        _rows("DELETE FROM FileWords")(repo)
    opened, read = set[str](), name_cascade.read_source_text

    def reads(path: Path, **how: str) -> str:
        opened.add(path.relative_to(repo.path).as_posix())
        return read(path, **how)

    monkeypatch.setattr(name_cascade, "read_source_text", reads)
    monkeypatch.setattr(refresh, "read_source_text", reads)
    repo.write("lib.py", FILES["lib.py"] + "\n\ndef alone7():\n    return 7\n\n\nclass Shelf:\n    height: int = 1\n")
    assert "Incremental build complete" in build(repo.path, _db(repo), incremental=True)
    alone = {path for path in FILES if path.startswith("other/")}
    if known:
        assert opened == {"other/f7.py", "says.py"}
    else:
        assert opened >= alone
    build(repo.path, tmp_path / "fresh/graph.db", incremental=False)
    assert not stored_db_diff(resolve_graph(_db(repo)), tmp_path / "fresh/graph.db")


def test_the_files_of_a_commit_need_no_folder(repo: Repo) -> None:
    """A review asks the graph of a commit whose files are on no disk any more."""
    build(repo.path, _db(repo), incremental=False)
    names = {name: {path for path, _, _ in _in_all_files(repo.path, name)} for name in NAMES}
    asked, files = Directory(resolve_graph(_db(repo))), {*FILES}
    shutil.rmtree(repo.path / "other")
    assert {name: asked.that_can_say([name], files, None) for name in NAMES} == names  # nor is a file named for nothing
    assert asked.that_can_say(["alone7"], files, repo.path) >= {
        path for path in FILES if path.startswith("other/")
    }  # it is not known any more
    assert Directory().that_can_say(["price"], files, None) == files


def test_the_uses_of_a_symbol_are_the_same_with_and_without(repo: Repo) -> None:
    asked = [
        "lib.py:price:Function",
        "shop.ts:addItem:Function",
        "shop.go:Weigh:Function",
        "src/lib.rs:haul:Function",
        "größe.py:größe:Function",
    ]

    def uses() -> list[dict[str, object]]:
        with GraphStore(resolve_graph(_db(repo))) as store:
            store.init_db(read_only=True)
            return [sites.as_dict() for sites in find_sites_of_each(store, asked, repo.path)]

    build(repo.path, _db(repo), incremental=False)
    known = uses()
    _rows("DELETE FROM FileWords")(repo)
    assert uses() == known and all(sites["hits"] for sites in known)
