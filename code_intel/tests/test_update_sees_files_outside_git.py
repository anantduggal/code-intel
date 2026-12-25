"""An update sees what changes beside the files git holds: one that git ignores or does not hold yet, a link that leads out
of the repository, a rule about what is ignored.

Each history is compared with a full build of the same tree on every stored column.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.freshness.revisions import graph_dir
from code_intel.graph_diff import load_graph
from code_intel.review.snapshot import commit_side
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.hermetic_git import own_settings
from code_intel.tests.test_update_sees_every_change import (
    FORGETS,
    STORES,
    TS,
    TSCONFIG,
    WORKSPACE,
    Step,
    _base,
    _deleted,
    _link,
    _named,
    _registry_is_a_link,
)
from pipeline import scan
from pipeline.file_state import FileState

GENERATED = "packages/web/tsconfig.gen.json"


def _aliases(repo: Repo, folder: str) -> None:
    repo.write(GENERATED, TSCONFIG.format(folder))


def _generated_aliases(repo: Repo) -> None:
    for path, text in {**TS, "packages/web/tsconfig.json": '{"extends": "./tsconfig.gen.json"}\n', ".gitignore": "*.gen.json\n"}.items():
        repo.write(path, text)


def _web_app(repo: Repo) -> None:
    repo.write("app.py", "from flask import Flask\n\napp = Flask(__name__)\n\n\n@app.route('/pay')\ndef pay():\n    return 'ok'\n")
    repo.write(".gitignore", ".code-intel.toml\n")


def _package_with_a_compiled_part(repo: Repo) -> None:
    repo.write("fast/__init__.py", "")
    repo.write("use.py", "from fast import _speed\n\n\ndef go():\n    return _speed.go()\n")
    repo.write(".gitignore", "*.so\n_speed/\n")


def _crate(held: bool) -> Step:
    def step(repo: Repo) -> None:
        for path, text in CRATE.items():
            repo.write(path, text)
        repo.write(".gitignore", "Cargo.toml\n")
        if held:
            repo.git("add", "-f", "Cargo.toml")

    return step


def _stub(held: bool) -> Step:
    """A stub beside a module that lacks the name: whether the import binds is the stub's to say."""

    def step(repo: Repo) -> None:
        repo.write("shop/rows.py", "x = 1\n")
        repo.write("shop/rows.pyi", "def made() -> int: ...\n")
        repo.write("shop/asks.py", "from shop.rows import made\n\n\ndef ask():\n    return made()\n")
        repo.write(".gitignore", "*.pyi\n")
        if held:
            repo.git("add", "-f", "shop/rows.pyi")

    return step


def _asks_for_a_module(repo: Repo) -> None:
    """``from shop import rows`` binds the module once git holds it, and before that only the name. No file mentions what
    the module defines: only its own name leads to the import."""
    repo.write("shop/__init__.py", "")
    repo.write("shop/asks.py", "from shop import rows\n\n\ndef ask():\n    return rows\n")


def _makes_folder(path: str) -> Step:
    return lambda repo: (repo.path / path).mkdir(parents=True)


def _table_without_its_rows(repo: Repo) -> None:
    repo.write("native/twice.c", "int twice(int x) { return 2 * x; }\n")
    repo.write(
        "native/table.c", 'int twice(int x);\nint (*table[])(int) = {\n#include "rows.def"\n};\nint first(void) { return table[0](1); }\n'
    )
    repo.write(".gitignore", "*.def\n")


def _rows_in_git(repo: Repo) -> None:
    repo.write("native/rows.def", "twice,\n")
    repo.git("add", "-f", "native/rows.def")


def _joins_and_leaves(path: str) -> tuple[Step, list[Step]]:
    """The file lies on disk, and only git's list changes until it goes."""
    text = "def made():\n    return 1\n"
    changes = [_named(path, text), _git("add", "-f", path), _git("rm", "-q", "--cached", path), _git("add", "-f", path)]
    return _asks_for_a_module, [*changes, _git("rm", "-q", "--cached", path), _deleted(path)]


def _ignored_setup(repo: Repo) -> None:
    repo.write("setup.py", "from setuptools import setup\n\nsetup(name='x')\n")
    repo.write(".gitignore", "setup.py\n")


def _links_out(name: str, text: str) -> Step:
    """``name`` is a link to a file of its own beside the repository, which holds ``text``."""

    def step(repo: Repo) -> None:
        outside = repo.path.parent / f"outside_{Path(name).name}"
        outside.write_text(text)
        _link(repo, name, str(outside))

    return step


GUIDE = "# Hooks\n\nWhat a sale runs.\n"


def _ignored_guide_links_out(repo: Repo) -> None:
    repo.write(".gitignore", "AGENTS.md\n")
    _links_out("hooks/AGENTS.md", GUIDE)(repo)


def _ignores(names: str) -> Step:
    return _named(".gitignore", names + "\n")


def _ignored_guide(repo: Repo) -> None:
    repo.write("hooks/AGENTS.md", GUIDE)
    repo.write(".gitignore", "AGENTS.md\n")


def _target_becomes_ignored(repo: Repo) -> None:
    repo.git("rm", "-q", "--cached", "hooks/plain.txt")
    repo.write(".gitignore", "plain.txt\n")


def _file_replaces_the_guide(repo: Repo) -> None:
    (repo.path / "hooks/AGENTS.md").unlink()
    repo.write("hooks/AGENTS.md", GUIDE)


def _crate_manifest_links_out(repo: Repo) -> None:
    for path, text in CRATE.items():
        repo.write(path, text)
    _links_out("Cargo.toml", CRATE["Cargo.toml"])(repo)


def _git(*args: str) -> Step:
    def step(repo: Repo) -> None:
        repo.git(*args)

    return step


#: ``main`` calls the crate's own library by its name, which only the manifest gives
CRATE = {
    "Cargo.toml": '[package]\nname = "counter"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": "pub fn next_total() -> i32 {\n    42\n}\n",
    "src/main.rs": "fn main() {\n    counter::next_total();\n}\n",
}

NOT_IN_GIT = {
    "settings appear": (_web_app, [_named(".code-intel.toml", '[frameworks]\ndisabled = ["flask"]\n')]),
    "settings go": (_web_app, [_named(".code-intel.toml", '[frameworks]\ndisabled = ["flask"]\n'), _deleted(".code-intel.toml")]),
    "an extended tsconfig that git ignores appears": (_generated_aliases, [lambda repo: _aliases(repo, "new")]),
    "it is edited": (_generated_aliases, [lambda repo: _aliases(repo, "old"), lambda repo: _aliases(repo, "new")]),
    "it goes": (_generated_aliases, [lambda repo: _aliases(repo, "old"), _deleted(GENERATED)]),
    "a compiled module appears": (_package_with_a_compiled_part, [_named("fast/_speed.cpython-312-darwin.so", "")]),
    "a folder of that name appears": (_package_with_a_compiled_part, [_named("fast/_speed/data.txt", "")]),
    "setup.py stays on disk": (
        _named("setup.py", "from setuptools import setup\n\nsetup(name='x')\n"),
        [_git("rm", "-q", "--cached", "setup.py")],
    ),
    "setup.py joins git unchanged": (_ignored_setup, [_git("add", "-f", "setup.py")]),
    "a guide becomes ignored": (_ignores(""), [_named("hooks/AGENTS.md", GUIDE), _ignores("AGENTS.md")]),
    "a guide is no longer ignored": (_ignored_guide, [_ignores("")]),
    "its folder becomes ignored": (_ignores(""), [_named("hooks/AGENTS.md", GUIDE), _ignores("hooks/")]),
    "what a link leads to becomes ignored": (_registry_is_a_link, [_target_becomes_ignored]),
    "what a link leads to is no longer ignored": (_registry_is_a_link, [_target_becomes_ignored, _ignores("")]),
    "a module appears, joins git, leaves it and goes": _joins_and_leaves("shop/rows.py"),
    "a package does": _joins_and_leaves("shop/rows/__init__.py"),
    "an empty folder has the name of a module": (_asks_for_a_module, [_makes_folder("shop/rows")]),
    "that folder goes": (_asks_for_a_module, [_makes_folder("shop/rows"), lambda repo: (repo.path / "shop/rows").rmdir()]),
    "a stub joins git unchanged": (_stub(held=False), [_git("add", "-f", "shop/rows.pyi")]),
    "a stub leaves git and stays on disk": (_stub(held=True), [_git("rm", "-q", "--cached", "shop/rows.pyi")]),
    "a text that C code includes joins git": (
        _table_without_its_rows,
        [_named("native/rows.def", "twice,\n"), _git("add", "-f", "native/rows.def")],
    ),
    "it leaves git and stays on disk": (
        _table_without_its_rows,
        [_named("native/rows.def", "twice,\n"), _git("add", "-f", "native/rows.def"), _git("rm", "-q", "--cached", "native/rows.def")],
    ),
    "a text that C code includes appears in git": (_table_without_its_rows, [_rows_in_git]),
    "Cargo.toml joins git unchanged": (_crate(held=False), [_git("add", "-f", "Cargo.toml")]),
    "Cargo.toml leaves git and stays on disk": (_crate(held=True), [_git("rm", "-q", "--cached", "Cargo.toml")]),
}


#: a link that leads out of the repository: no file behind it is read
LINKS_OUT = {
    "a source file becomes one": (_named("shop.py", STORES), [_links_out("shop.py", FORGETS)]),
    "it was one": (_links_out("shop.py", STORES), [lambda repo: (repo.path / "shop.py").unlink(), _named("shop.py", STORES)]),
    "a project file behind one is edited": (
        _crate_manifest_links_out,
        [_links_out("Cargo.toml", CRATE["Cargo.toml"].replace("counter", "other"))],
    ),
    "a guide becomes one": (_named("hooks/AGENTS.md", GUIDE), [_links_out("hooks/AGENTS.md", GUIDE)]),
    "a guide of the same text replaces one, in no commit": (
        _ignored_guide_links_out,
        [_file_replaces_the_guide],
    ),
}


@pytest.mark.parametrize("name", LINKS_OUT)
def test_an_update_sees_a_link_out_of_the_repository_come_and_go(tmp_path: Path, name: str) -> None:
    before, changes = LINKS_OUT[name]
    steps = [("before", before), *((f"dirty_{n}", step) for n, step in enumerate(changes))]
    results = run_replay(tmp_path, [*steps, ("dirty_edit", _named("hooks/other.py", "x = 3\n"))], start=[_base])
    for step in results:
        assert step.diff.empty, (step.name, step.diff.summary())
        assert step.db_diff == "", (step.name, step.db_diff)
        assert step.strict == [], (step.name, [str(v) for v in step.strict])
    if name == "a project file behind one is edited":
        assert results[-2].incremental_path_taken  # what is not read is no reason to build in full


@pytest.mark.parametrize("name", NOT_IN_GIT)
def test_an_update_sees_a_file_git_does_not_hold(tmp_path: Path, name: str) -> None:
    before, changes = NOT_IN_GIT[name]
    steps = [*((f"dirty_{n}", step) for n, step in enumerate(changes)), ("dirty_edit", _named("hooks/other.py", "x = 3\n"))]
    results = run_replay(tmp_path, steps, start=[_base, before])
    for step in results:
        assert step.diff.empty, (step.name, step.diff.summary())
        assert step.db_diff == "", (step.name, step.db_diff)
        assert step.strict == [], (step.name, [str(v) for v in step.strict])
    assert results[-1].incremental_path_taken  # what git does not hold is no reason to rebuild every time


def _manifest(db: Path) -> str:
    return (graph_dir(db) / "manifest.json").read_text()


def _build(repo: Repo, db: Path, *options: str) -> str:
    done = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), *options])
    assert done.exit_code == 0, done.output
    return done.output


@pytest.mark.parametrize("folder", ["", "frontend/"], ids=["alone", "in its own frontend/ beside --frontend"])
@pytest.mark.parametrize("rules", [".gitignore", ".git/info/exclude", "the user's own"])
def test_a_rule_that_comes_or_goes_is_seen_when_nothing_else_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rules: str, folder: str
) -> None:
    """git holds a link and not what it leads to: once that is ignored the update takes its text out, and back in later."""
    repo, db = Repo(tmp_path / "repo"), tmp_path / "out" / "graph.db"
    for name in ("a", "b", "c", "d"):
        repo.write(f"{name}.py", f"def {name}():\n    return 1\n")
    repo.write("late.py", "def key():\n    return 1\n")
    (repo.path / folder).mkdir(exist_ok=True)
    _link(repo, f"{folder}n.py", "../late.py" if folder else "late.py")
    repo.git("add", "a.py", "b.py", "c.py", "d.py", f"{folder}n.py")
    repo.git("commit", "-qm", "base")
    options = []
    if folder:
        beside = Repo(tmp_path / "beside")
        beside.write("src/a.ts", "export const a = 1\n")
        beside.commit("base")
        options = ["--frontend", str(beside.path)]
    if rules == "the user's own":
        ignored = tmp_path / "ignored"
        (tmp_path / "gitconfig").write_text(own_settings(f"[core]\n\texcludesFile = {ignored}\n"))
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    else:
        ignored = repo.path / rules
        ignored.parent.mkdir(exist_ok=True)

    def holds_key(*mode: str) -> bool:
        _build(repo, db, *options, *mode)
        graph = load_graph(graph_dir(db))
        return any(node.name == "key" for node in graph.iter_nodes())

    assert holds_key()
    ignored.write_text("late.py\n")
    assert not holds_key("--incremental")
    ignored.write_text("")
    assert holds_key("--incremental")


@pytest.mark.parametrize("held", [True, False], ids=["in git", "not in git"])
def test_no_digest_of_a_file_outside_the_repository_is_kept(tmp_path: Path, held: bool) -> None:
    text = "[project]\nname = 'another'\n"
    repo = Repo(tmp_path / "repo")
    _base(repo)
    repo.commit("base")
    _links_out("pyproject.toml", text)(repo)
    if held:
        repo.commit("a link")
    _build(repo, tmp_path / "out" / "graph.db")
    kept = _manifest(tmp_path / "out" / "graph.db")
    assert '"pyproject.toml"' in kept  # an update still notices when it changes
    assert hashlib.sha256(text.encode()).hexdigest() not in kept


def _git_that_also_lists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listing: str, names: str) -> None:
    """Linux allows any bytes in a name. A Mac's disk does not, so git's answer to ``listing`` is given them here."""
    real = shutil.which("git")
    fake = tmp_path / "bin" / "git"
    fake.parent.mkdir()
    fake.write_text(f"""#!/bin/sh
"{real}" "$@" || exit $?
case "$*" in {listing}) printf '{names}' ;; esac
""")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")


FILES = "*ls-files*--cached*--others*"  # with -v: "?" before a new name, "H" before one that git holds
IGNORED = "*ls-files*--ignored*"


def test_a_name_that_is_no_utf8_stops_no_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _git_that_also_lists(tmp_path, monkeypatch, FILES, r"? caf\351/AGENTS.md\0? caf\351.py\0")
    repo = Repo(tmp_path / "repo")
    _base(repo)
    repo.commit("base")
    db = tmp_path / "out" / "graph.db"
    _build(repo, db)
    repo.write("hooks/other.py", "x = 3\n")
    assert "Incremental build complete" in _build(repo, db, "--incremental", "--verbose")


def test_an_update_gives_its_reason_for_a_name_that_is_no_utf8(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = Repo(tmp_path / "repo")
    _base(repo)
    repo.commit("base")
    db = tmp_path / "out" / "graph.db"
    _build(repo, db)
    _git_that_also_lists(tmp_path, monkeypatch, IGNORED, r"caf\351/setup.py\0")
    real = scan.file_state
    there = FileState(1, 1, 1, 1, "text")
    monkeypatch.setattr(scan, "file_state", lambda path, stored=None: there if path.name == "setup.py" else real(path, stored))
    said = _build(repo, db, "--incremental", "--verbose")
    assert (
        r"caf\udce9/setup.py changed what a Python project installs or tests, which decides links" in said
        and "Incremental build failed" not in said
    )


def test_a_build_names_what_it_left_out_also_when_the_name_is_no_utf8(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = Repo(tmp_path / "repo")
    _base(repo)
    (tmp_path / "outside").mkdir()
    (repo.path / "vendor").symlink_to(tmp_path / "outside")
    repo.commit("base")
    _git_that_also_lists(tmp_path, monkeypatch, FILES, r"H vendor/caf\351.py\0")
    assert r"vendor/caf\udce9.py" in _build(repo, tmp_path / "out" / "graph.db")


def test_an_update_links_a_package_whose_first_file_is_no_longer_ignored(tmp_path: Path) -> None:
    """All of ``packages/ui`` but its package.json is ignored, so its tsconfig.json was looked for in vain. The first file that is
    not gives the package a name to import, and no other file says so."""
    repo = Repo(tmp_path / "repo")
    app = {f"packages/app/src/p{i}.ts": f"export const p{i} = {i}\n" for i in range(12)}
    app["packages/app/src/z.ts"] = "import { u } from '@x/ui'\nexport const z = u()\n"
    app["packages/app/package.json"] = '{"name": "@x/app"}\n'
    app["packages/app/tsconfig.json"] = '{"compilerOptions": {"baseUrl": "."}}\n'
    for path, text in {**WORKSPACE, **app}.items():
        repo.write(path, text)
    repo.write(".gitignore", "packages/ui/\n")
    repo.commit("base")
    repo.write("packages/ui/package.json", '{"name": "@x/ui", "main": "src/index.ts"}\n')
    repo.write("packages/ui/src/index.ts", "export function u() { return 1 }\n")

    def links(db: Path, *options: str) -> set[tuple[str, str, str]]:
        _build(repo, db, "--frontend", str(repo.path), *options)
        return {(e.source_id, e.target_id, e.type) for e in load_graph(graph_dir(db)).iter_edges()}

    updated = tmp_path / "updated" / "graph.db"
    before = links(updated)
    repo.write(".gitignore", "")
    fresh = links(tmp_path / "fresh" / "graph.db")
    assert any("app/src/z.ts" in source and "ui/src/index.ts" in target for source, target, _ in fresh - before)
    assert links(updated, "--incremental") == fresh


@pytest.mark.parametrize("beside", [True, False], ids=["core.bare beside the files", "a folder of work trees"])
def test_a_build_works_where_git_refuses_to_list_what_it_does_not_hold(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, beside: bool
) -> None:
    """None of those files is known then, and it says so: no guide is read, since nothing says whether git ignores it."""
    scan._say_not_known.cache_clear()  # it is said once a folder, and pytest can give a folder of the test before again
    repo = Repo(tmp_path / "repo")
    _ignored_guide(repo)
    _base(repo)
    repo.commit("base")
    if beside:
        repo.git("config", "core.bare", "true")
    else:  # .git names a bare repository
        (repo.path / ".git").rename(repo.path / ".bare")
        repo.write(".git", "gitdir: ./.bare\n")
        repo.git("config", "core.bare", "true")

    def rows(name: str, *options: str) -> list[str]:
        _build(repo, tmp_path / name / "graph.db", *options)
        assert "AGENTS.md" not in _manifest(tmp_path / name / "graph.db")
        graph = load_graph(graph_dir(tmp_path / name / "graph.db"))
        return sorted(map(repr, [*graph.iter_nodes(), *graph.iter_edges()]))

    assert scan.files_named("AGENTS.md", repo.path) == []
    before = rows("kept")
    assert sum("are not known: fatal: this operation must be run in a work tree" in m for m in caplog.messages) == 1
    repo.write("hooks/other.py", "def later():\n    return 3\n")
    after = rows("kept", "--incremental")
    assert after == rows("fresh") and after != before


def test_a_review_says_nothing_of_the_files_beside_a_commit(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """It reads a commit from a folder of its own, which is no repository: there are no other files to know of."""
    repo = Repo(tmp_path / "repo")
    _base(repo)
    files = commit_side(repo.path, repo.commit("base"), tmp_path / "side", None, "").files
    assert files and not [m for m in caplog.messages if "not known" in m]
