"""A question that does not wait for a slow language takes a changed settings file in as a whole, or has all of it as it was before."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.freshness import unreadable
from code_intel.freshness.revisions import resolve_graph
from code_intel.tests.differential import Repo, build, stored_db_diff

PROJECT = '[project]\nname = "shop"\nversion = "1"\n'
SCRIPT = '\n[project.scripts]\nold = "shop.tax:old_rate"\n'
MOVES = '\n[tool.setuptools.package-dir]\n"" = "lib"\n'
FILES = {
    ".gitignore": ".code-intel/\n",
    "pyproject.toml": PROJECT,
    "package.json": '{"name": "shop"}\n',
    ".github/workflows/ci.yml": "on: push\n",
    "shop/__init__.py": "",
    "shop/tax.py": "def rate():\n    return 1\n\n\ndef old_rate():\n    return 0\n",
    "shop/cart.py": "from shop.tax import rate\n\n\ndef total(x):\n    return x + rate()\n",
    "shop/job.py": "def run():\n    return 1\n\n\nrun()\n",
    "lib/till/__init__.py": "",
    "lib/till/drawer.py": "def drawer():\n    return 1\n",
    "shop/till.py": "from till.drawer import drawer\n\n\ndef opened():\n    return drawer()\n",
    "app/page.tsx": "export default function Page() {\n  return null\n}\n",
}
SLOW = {
    "c": {"till.c": "int open_till(void) { return 1; }\n"},
    "rust": {
        "Cargo.toml": '[package]\nname = "till"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "pub fn open() -> u32 {\n    1\n}\n",
    },
}
#: What is edited, and whether the question takes it in.
EDITS = {
    "a script": ("pyproject.toml", PROJECT + SCRIPT, True),
    "a script, and where imports lead": ("pyproject.toml", PROJECT + SCRIPT + MOVES, False),
    "a framework": ("package.json", '{"name": "shop", "dependencies": {"next": "14.0.0"}}\n', True),
    "a workflow": (".github/workflows/ci.yml", "on: push\njobs:\n  one:\n    steps:\n      - run: python shop/job.py\n", True),
    "the crate of rust": ("Cargo.toml", '[package]\nname = "store"\nversion = "0.1.0"\nedition = "2021"\n', False),
}


class _Asked:
    """A project with a graph, and what a question on it leaves behind."""

    def __init__(self, folder: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]) -> None:
        monkeypatch.setenv("XDG_CACHE_HOME", str(folder / "cache"))
        self.folder, self.files, self.repo = folder, files, Repo(folder / "repo")
        for name, text in files.items():
            self.repo.write(name, text)
        self.repo.commit("shop")
        self.db = self.repo.path / ".code-intel" / "graph.db"
        build(self.repo.path, self.db, incremental=False)

    def write(self, path: str, text: str | None) -> None:
        if text is None:
            (self.repo.path / path).unlink()
        else:
            self.repo.write(path, text)

    def ask(self) -> str:
        asked = CliRunner().invoke(cli, ["callers", "shop/tax.py:rate:Function", "--repo", str(self.repo.path)], catch_exceptions=False)
        assert asked.exit_code == 0
        return asked.stderr

    def kept(self, text: str) -> list[Path]:
        """The files beside the graph that hold the text."""
        return [path for path in self.db.parent.rglob("*") if path.is_file() and text.encode() in path.read_bytes()]

    def differs_from_a_build(self, before: Iterable[str] = ()) -> str:
        """From one of the files as they are, those of ``before`` as they were in the beginning."""
        now = {path: file.read_text() if (file := self.repo.path / path).exists() else None for path in before}
        for path in now:
            self.write(path, self.files.get(path))
        build(self.repo.path, fresh := self.folder / "fresh" / "graph.db", incremental=False)
        for path, text in now.items():
            self.write(path, text)
        return stored_db_diff(self.db, fresh)


MORE = "from shop.tax import rate\n\n\ndef more():\n    return rate()\n"


@pytest.mark.parametrize("committed", [False, True], ids=["saved", "committed"])
@pytest.mark.parametrize(("slow", "edit"), [(s, e) for s in SLOW for e in EDITS if s == "rust" or EDITS[e][0] != "Cargo.toml"])
def test_an_answer_has_all_of_a_settings_file_or_none_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slow: str, edit: str, committed: bool
) -> None:
    """Forth and back, each time beside an edit in Python: the graph is that of a build of the same files."""
    path, text, taken = EDITS[edit]
    asked = _Asked(tmp_path, monkeypatch, FILES | SLOW[slow])
    asked.write(path, text)
    asked.write("shop/more.py", MORE)
    if committed:
        asked.repo.commit("forth")
    assert (f"{path} changed since the graph was built" in asked.ask()) == (not taken)
    assert asked.differs_from_a_build(before=[] if taken else [path]) == ""
    asked.write(path, asked.files[path])
    if committed:
        asked.repo.commit("back")
    assert "changed since the graph was built;" not in asked.ask()
    assert asked.differs_from_a_build() == ""


DELETED = {
    "pyproject.toml": PROJECT + MOVES,
    "setup.cfg": "[options.entry_points]\nconsole_scripts =\n    old = shop.tax:old_rate\n",
    "shop/setup.py": "from shop.tax import rate as configure\n",
}


@pytest.mark.parametrize("path", DELETED)
def test_a_settings_file_that_is_deleted_is_read_as_it_was_until_the_next_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    uses = (
        {"shop/ready.py": "from shop.setup import configure\n\n\ndef ready():\n    return configure()\n"} if path == "shop/setup.py" else {}
    )
    asked = _Asked(tmp_path, monkeypatch, FILES | SLOW["rust"] | uses | {path: DELETED[path]})
    asked.write(path, None)
    asked.write("shop/till.py", FILES["shop/till.py"] + "\n\ndef closed():\n    return drawer()\n")
    if uses:
        asked.write("shop/ready.py", uses["shop/ready.py"] + "\n\ndef again():\n    return configure()\n")
    assert f"{path} changed since the graph was built" in asked.ask()
    assert asked.differs_from_a_build(before=[path]) == ""


def test_a_file_that_git_ignores_is_in_no_list_of_its_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A Makefile that a tool writes. C reads it; the stages over the whole graph read those that git lists, and its old text is kept nowhere."""
    runs = "all:\n\tpython shop/job.py\n\tcc -o till till.c\n"
    sources = {"till.c": "int open_till(void) { return 1; }\n", "Makefile": runs, ".gitignore": ".code-intel/\nMakefile\n"}
    asked = _Asked(tmp_path, monkeypatch, FILES | sources)
    asked.write("Makefile", runs + "\tcc -DMORE -o more till.c\n")
    asked.write("shop/more.py", MORE)
    assert "Makefile changed since the graph was built" in asked.ask()
    assert asked.differs_from_a_build(before=["Makefile"]) == ""


@pytest.mark.parametrize("why", ["the first test comes", "the old text is lost"])
def test_a_question_that_has_to_build_the_whole_graph_reads_every_file_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    asked = _Asked(
        tmp_path, monkeypatch, FILES | SLOW["rust"] | {"pyproject.toml": PROJECT + '\n[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'}
    )
    asked.write("src/lib.rs", SLOW["rust"]["src/lib.rs"] + "\npub fn shut() -> u32 {\n    open()\n}\n")
    asked.write("shop/more.py", MORE)
    if why == "the first test comes":
        asked.write("tests/test_tax.py", "from shop.tax import rate\n\n\ndef test_rate():\n    assert rate() == 1\n")
    else:
        asked.write("pyproject.toml", PROJECT + MOVES)
        monkeypatch.setattr(unreadable, "last_text", lambda *_: None)
    assert "the answer has it as before" not in asked.ask()
    assert asked.differs_from_a_build() == ""


def test_the_text_of_a_settings_file_that_a_question_took_in_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two edits that nobody commits: the second one moves an import, and no question builds the whole graph for it."""
    asked = _Asked(tmp_path, monkeypatch, FILES | SLOW["rust"])
    asked.write("pyproject.toml", taken := PROJECT + SCRIPT)
    asked.write("shop/more.py", MORE)
    assert "the answer has it as before" not in asked.ask()
    asked.files["pyproject.toml"] = taken
    asked.write("pyproject.toml", taken + MOVES)
    asked.write("shop/more.py", MORE + "\n\ndef again():\n    return rate()\n")
    assert "pyproject.toml changed since the graph was built" in asked.ask()
    assert asked.differs_from_a_build(before=["pyproject.toml"]) == ""


def test_settings_behind_a_link_are_read_by_no_stage_however_often_they_are_edited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    linked = "[options]\npackage_dir =\n    = lib\n"
    asked = _Asked(tmp_path, monkeypatch, FILES | SLOW["rust"] | {"conf/setup.cfg": linked})
    (asked.repo.path / "setup.cfg").symlink_to("conf/setup.cfg")
    asked.repo.commit("a link")
    build(asked.repo.path, asked.db, incremental=False)
    asked.write("conf/setup.cfg", linked + "# once\n")
    asked.write("shop/more.py", MORE)
    asked.ask()
    asked.write("conf/setup.cfg", linked + "# twice\n")
    asked.write("setup.py", "from setuptools import setup\n\nsetup(package_dir={'': 'other'})\n")
    asked.write("shop/till.py", FILES["shop/till.py"] + "\n\ndef closed():\n    return drawer()\n")
    asked.ask()
    asked.write("conf/setup.cfg", linked + "# once\n")
    asked.write("setup.py", None)
    asked.ask()
    assert asked.differs_from_a_build() == ""


def test_no_settings_that_can_hold_a_key_are_kept_beside_the_graph(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A question keeps the settings that it takes in, for the next one can have to leave them; not those that nobody leaves, nor what the
    user hides from git."""

    asked = _Asked(tmp_path, monkeypatch, FILES | SLOW["rust"] | {"setup.cfg": "[metadata]\nname = shop\n"})
    asked.repo.git("update-index", "--skip-worktree", "setup.cfg", ".github/workflows/ci.yml")
    asked.write("setup.cfg", "[metadata]\nname = shop\n# hidden-key\n")
    asked.write(".github/workflows/ci.yml", "on: push\nenv:\n  KEY: hidden-key\n")
    asked.write("credentials.yml", "key: hidden-key\n")
    asked.write("pyproject.toml", PROJECT + "# taken in\n")
    asked.write("shop/more.py", MORE)
    assert "the answer has it as before" not in asked.ask()
    assert not asked.kept("hidden-key")
    [copy] = asked.kept("# taken in")
    assert copy.stat().st_mode & 0o077 == 0

    asked.repo.git("update-index", "--skip-worktree", "pyproject.toml")
    asked.write("shop/more.py", MORE + "\n\ndef again():\n    return rate()\n")
    asked.ask()
    assert not [path for path in asked.kept("# taken in") if path.is_relative_to(resolve_graph(asked.db).parent)]


def test_where_a_question_waits_for_every_change_no_settings_are_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _Asked(tmp_path, monkeypatch, FILES)
    asked.write("pyproject.toml", PROJECT + "# taken in\n")
    asked.write("shop/more.py", MORE)
    asked.ask()
    build(asked.repo.path, asked.db, incremental=False)
    assert resolve_graph(asked.db).exists() and not asked.kept("# taken in")
