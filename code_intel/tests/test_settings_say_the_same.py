"""Beside a language whose update takes long, a question makes no update for an edited settings file that tells the graph nothing new."""

from __future__ import annotations

import builtins
import io
import os
import traceback
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.commands import cli
from code_intel.db import GraphStore
from code_intel.freshness import ask, current
from code_intel.freshness.revisions import resolve_graph
from code_intel.graph_diff import diff_graphs
from code_intel.tests.differential import build, load
from code_intel.tests.test_settings_are_read_or_left import FILES, PROJECT, SLOW, _Asked
from pipeline import repo_files
from pipeline.fingerprint import BuildManifest

WORKFLOW = "on: push\njobs:\n  one:\n    steps:\n      - uses: actions/checkout@v4\n      - run: python shop/job.py\n"
TASKS = '\n[tool.tasks]\nrate = "shop.tax:old_rate"\n'
SETTINGS = {
    "pyproject.toml": PROJECT + TASKS,
    "setup.cfg": "[metadata]\nname = shop\n",
    "justfile": "run:\n  python shop/job.py\n",
    "run.sh": "torchrun shop/job.py\n",
    "Dockerfile": "FROM python\nCOPY . .\nCMD python shop/job.py\n",
    ".github/workflows/ci.yml": WORKFLOW,
    "mkdocs.yml": "site_name: shop\nhooks:\n  - shop/hooks.py\n",
    "asv.conf.json": '{"benchmark_dir": "shop/bench"}\n',
    ".mocharc.json": '{"require": "./app/setup.ts"}\n',
    "AGENTS.md": "# Shop\n\nSells things.\n\nMore of it.\n",
    "shop/AGENTS.md": "# Its code\n\nThe shop.\n",
    "index.html": "<h1>Shop</h1>\n<a onclick='up()'>Open</a>\n<a onclick='shut()'>Shut</a>\n",
}
PROJECT_FILES = (
    FILES
    | SLOW["c"]
    | SETTINGS
    | {"Procfile": "#!/usr/bin/env python3\ndef started():\n    return 1\n", "tests/data.json": '{"a": 1}\n'}
    | {"docs/site.yml": SETTINGS["mkdocs.yml"] + "# the same\n", "frontend/migrations/one.ts": "export function up() {\n  return 1\n}\n"}
    | {"frontend/.mocharc.json": '{"x": 1}\n'}
    | {"shop/hooks.py": "def on_config(config):\n    return config\n", "app/setup.ts": "export function setup() {\n  return 1\n}\n"}
)
SAME = [
    ("pyproject.toml", PROJECT.replace('"1"', '"2"') + TASKS + "# the end\n"),
    ("setup.cfg", "[metadata]\nname = shop\nversion = 2\n"),
    ("justfile", "# all of it\nrun:\n  python shop/job.py\nlint:\n  ruff check .\n"),
    ("run.sh", "set -e\ntorchrun --nproc 8 shop/job.py\n"),
    (".github/workflows/ci.yml", WORKFLOW.replace("@v4", "@v5") + "      - run: ruff check .\n"),
    ("AGENTS.md", "# Our shop\n\nSells things.\n\nNothing more of it.\n"),
    ("index.html", "<h1>Our Page</h1>\n<a class=big onclick='up()'>Open it</a>\n<p>Or</p>\n<a onclick='shut()'>Shut</a>\n"),
    ("tests/data.json", '{"a": 2}\n'),  # opened, and asked nothing
]
ANOTHER = {
    "a script": ("pyproject.toml", PROJECT + TASKS + '\n[project.scripts]\nrate = "shop.tax:rate"\n'),
    "the line of a path": ("pyproject.toml", PROJECT + "# the tasks\n" + TASKS),
    "a step that starts a script": (".github/workflows/ci.yml", WORKFLOW + "      - run: python shop/cart.py\n"),
    "the line of a file that is handed over": (".mocharc.json", '{\n  "require": "./app/setup.ts"\n}\n'),
    "a program that is none any more": ("Procfile", "#!/bin/sh\necho 1\n"),
    "a hook": ("mkdocs.yml", "site_name: shop\n"),
    "a link to one that says the same": ("mkdocs.yml", Path("docs/site.yml")),
    "a name in a page": ("index.html", SETTINGS["index.html"] + "<a onclick='Page()'>Page</a>\n"),
    "the line of a name in a page": ("index.html", "<p>Our</p>\n" + SETTINGS["index.html"]),
    "what a folder is for": ("shop/AGENTS.md", "# Its code\n\nDeprecated: ask the till.\n"),
}


def test_settings_that_say_what_they_said_make_no_update(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _Asked(tmp_path, monkeypatch, PROJECT_FILES)
    graph = resolve_graph(asked.db)
    for path, text in SAME:
        asked.write(path, text)
        assert (asked.ask(), resolve_graph(asked.db)) == ("", graph), path
    with monkeypatch.context() as patch:
        patch.setattr(current, "compare", None)  # the second question compares nothing
        assert asked.ask() == ""
    build(asked.repo.path, fresh := tmp_path / "fresh" / "graph.db", incremental=False)
    there = diff_graphs(load(graph), load(fresh), attrs=True)  # all but the size of these files
    assert not (
        there.nodes_only_a or there.nodes_only_b or there.nodes_changed or there.edges_only_a or there.edges_only_b or there.edges_changed
    )


@pytest.mark.parametrize("edit", ANOTHER)
def test_settings_that_say_something_else_are_taken_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit: str) -> None:
    path, text = ANOTHER[edit]
    asked = _Asked(tmp_path, monkeypatch, PROJECT_FILES)
    before = load(resolve_graph(asked.db))
    if isinstance(text, Path):
        asked.write(path, None)
        (asked.repo.path / path).symlink_to(text)
    else:
        asked.write(path, text)
    asked.ask()
    assert asked.differs_from_a_build() == ""
    there = diff_graphs(before, load(resolve_graph(asked.db)), attrs=True)
    assert there.nodes_changed or there.nodes_only_a, "the edit changes nothing, so this proves nothing"


def test_a_page_is_no_matter_until_a_name_is_looked_for_in_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _Asked(
        tmp_path,
        monkeypatch,
        SLOW["c"] | {"shop/tax.py": FILES["shop/tax.py"], "app/start.ts": "console.log(1)\n", "docs/index.html": "<h1>Till</h1>\n"},
    )
    graph = resolve_graph(asked.db)
    asked.write("docs/index.html", "<h1>Our till</h1>\n<a onclick='up()'>Open</a>\n")
    assert (asked.ask(), resolve_graph(asked.db)) == ("", graph)
    asked.write("app/setup.ts", "export function up() {\n  return 1\n}\n")
    asked.ask()
    assert asked.differs_from_a_build() == ""
    with GraphStore(resolve_graph(asked.db)) as store:
        store.init_db(read_only=True)
        assert "docs/index.html:2" in str(store.query("SELECT * FROM CodeNode WHERE name = 'up'"))


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("docs/index.html", "<h1>Our till</h1>\n<script type=module src='../web/price.js'></script>\n"),
        ("setup.cfg", "[metadata]\nname = till\n"),
    ],
)
def test_the_first_script_beside_settings_that_say_the_same_is_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, text: str
) -> None:
    settings = {"docs/index.html": "<h1>Till</h1>\n", "setup.cfg": "[metadata]\nname = till\nversion = 1\n"}
    asked = _Asked(tmp_path, monkeypatch, SLOW["c"] | {"shop/tax.py": FILES["shop/tax.py"]} | settings)
    asked.write(path, text)
    asked.write("web/price.js", "export function price() {\n  return 1\n}\n")
    asked.ask()
    assert asked.differs_from_a_build() == ""
    with GraphStore(resolve_graph(asked.db)) as store:
        store.init_db(read_only=True)
        assert store.query("SELECT file_path FROM CodeNode WHERE name = 'price'") == [("web/price.js",)]


def test_settings_of_a_frontend_are_found_however_its_path_is_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _Asked(tmp_path, monkeypatch, PROJECT_FILES)
    (tmp_path / "way").symlink_to(asked.repo.path)
    by_hand = ["build", "--repo", str(asked.repo.path), "--db", str(asked.db), "--frontend", str(tmp_path / "way" / "frontend")]
    assert CliRunner().invoke(cli, by_hand, catch_exceptions=False).exit_code == 0
    asked.write("frontend/.mocharc.json", '{"folder": "./migrations"}\n')
    asked.ask()
    with GraphStore(resolve_graph(asked.db)) as store:
        store.init_db(read_only=True)
        assert "frontend/.mocharc.json:1" in str(store.query("SELECT * FROM CodeNode WHERE name = 'up'"))


def test_an_edit_that_comes_while_a_question_is_answered_is_not_taken_for_one_that_was_compared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _Asked(tmp_path, monkeypatch, PROJECT_FILES)
    note = ask._note

    def after_one_more_edit(*args: Any) -> None:
        asked.write(*ANOTHER["a script"])
        note(*args)

    asked.write(*SAME[0])
    with monkeypatch.context() as patch:
        patch.setattr(ask, "_note", after_one_more_edit)
        assert asked.ask() == ""
    asked.ask()
    assert asked.differs_from_a_build() == ""


def test_a_settings_file_that_a_stage_failed_on_is_taken_in_once_it_is_mended(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    broken = SETTINGS["mkdocs.yml"] + "strict: !!bool maybe\n"
    asked = _Asked(tmp_path, monkeypatch, PROJECT_FILES | {"mkdocs.yml": broken})
    asked.write("mkdocs.yml", broken.replace("maybe", "yes"))
    asked.ask()
    assert asked.differs_from_a_build() == ""


def test_no_stage_over_the_whole_graph_takes_all_of_a_settings_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Else each edit of the file makes an update. By the notes of the build, and by who opens the file at all while such a stage runs."""
    real, opened = io.open, set[tuple[str, str]]()

    def noting(file: Any, *args: Any, **kwargs: Any) -> Any:
        name = os.path.relpath(os.fspath(file), tmp_path / "repo") if isinstance(file, str | os.PathLike) else ""
        if name in SETTINGS and repo_files._kind.get() in ("whole_graph", "routes") and not repo_files._answered.get():
            ours = [frame.filename for frame in traceback.extract_stack() if f"{os.sep}pipeline{os.sep}" in frame.filename]
            opened.add((name, Path(ours[-1]).name))
        return real(file, *args, **kwargs)

    monkeypatch.setattr(io, "open", noting)
    monkeypatch.setattr(builtins, "open", noting)
    asked = _Asked(tmp_path, monkeypatch, PROJECT_FILES)
    manifest = BuildManifest.load(resolve_graph(asked.db).parent)
    assert manifest is not None
    questions = {name: [q for kind in manifest.looked_for.answers.get(name, {}).values() for q in kind] for name in SETTINGS}
    assert [name for name, those in questions.items() if not those or repo_files._ALL_OF_IT in those] == []
    assert not [q for those in questions.values() for q in those if "./app/setup.ts" in q], "a piece of the text is kept beside the graph"
    assert {name for name, _ in opened} >= {"pyproject.toml", "justfile"} and {by for _, by in opened} <= {"repo_files.py", "file_state.py"}
