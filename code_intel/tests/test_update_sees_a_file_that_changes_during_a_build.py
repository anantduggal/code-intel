"""A file that comes, goes or changes while a build runs: one stage worked without what another one saw. The next
update sees it, also when the file is by then what it was at first."""

from __future__ import annotations

import importlib
import pkgutil
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.freshness.revisions import graph_dir
from code_intel.graph_diff import load_graph
from code_intel.tests.differential import Repo
from code_intel.tests.test_update_sees_every_change import TS, Step, _deleted, _link, _named
from pipeline.fingerprint import _was_listed

# Three folders, or the walk would take the alias's own for the only source folder and leave the edited file out.
TSCONFIG = '{{"include": ["old", "new", "src"], "compilerOptions": {{"baseUrl": ".", "paths": {{"@/*": ["{0}/*"]}}}}}}\n'
# The same from a folder below: what a tsconfig says counts from its own folder, also for the one that extends it.
BELOW = TSCONFIG.replace('"old", "new", "src"', '"../old", "../new", "../src"').replace('"baseUrl": "."', '"baseUrl": ".."')
SIDE_FILE = "packages/web/src/side.ts"


def _guide(repo: Repo) -> None:
    repo.write("pad/AGENTS.md", "# Pad\n\nThe legacy padding service.\n")


def _aliases(folder: str, path: str = "packages/web/tsconfig.json") -> Step:
    return _named(path, TSCONFIG.format(folder))


def _prepared(repo: Repo) -> None:
    """A tool prepares folders beside the repository, and then moves them to their places."""
    shutil.copytree(repo.path / "pad", repo.path.parent / "pad")
    (repo.path.parent / "pad" / "AGENTS.md").write_text("# Pad\n\nThe legacy padding service.\n")
    (repo.path.parent / "ready").mkdir()
    (repo.path.parent / "ready" / "tsconfig.json").write_text(BELOW.format("new"))


def _swaps_pad(repo: Repo) -> None:
    shutil.rmtree(repo.path / "pad")
    (repo.path.parent / "pad").rename(repo.path / "pad")


def _moves_in(repo: Repo) -> None:
    shutil.rmtree(repo.path / "packages/web/.gen", ignore_errors=True)
    (repo.path.parent / "ready").rename(repo.path / "packages/web/.gen")


GENERATED = "packages/web/.gen/tsconfig.json"
EXTENDS = {**TS, "packages/web/tsconfig.json": '{"extends": "./.gen/tsconfig.json"}\n', ".gitignore": ".gen\n"}
LISTS_GUIDES, WALKS = "pipeline.repo_files.named", "pipeline.ts_file_walker.source_files"
RESOLVES = "pipeline.ts_import_resolver.module_resolver"  # after the walk: imports ask for the settings and the packages
LISTS_AGAIN = "pipeline.dead_code.folder_purposes"  # after the communities have read the guides
GUIDE = {"pad/AGENTS.md": "# Pad\n\nThe first legacy service.\n"}
PARSES = "pipeline.parser.extract_file_symbols"
COMPILED = {"pad/__init__.py": "", "pad/_speed.so": "x"}
LIBRARY = {  # the script makes ``pad/m3.py`` a program, whose public names are not the library's API
    "pyproject.toml": '[project]\nname = "pad"\nversion = "1"\n',
    "pad/__init__.py": "",
    "train.sh": "python pad/m3.py\n",
}
PACKAGES = {
    **TS,
    "packages/lib/package.json": '{"name": "@shop/lib"}\n',
    "packages/lib/index.ts": "export const lib = 1\n",
    "packages/web/uses.ts": 'import { lib } from "@shop/lib"\n\nexport const used = lib\n',
}
WHILE_IT_RUNS = {
    # one stage lists the guides before it comes, and a later one after
    "a guide comes": ({}, LISTS_GUIDES, _guide),
    "a guide changes": (
        GUIDE,
        LISTS_GUIDES,
        _guide,
    ),
    "a guide goes": (GUIDE, LISTS_AGAIN, _deleted("pad/AGENTS.md")),
    "a guide goes before it is listed": (GUIDE, "pipeline.community.folder_purposes", _deleted("pad/AGENTS.md")),
    "a guide comes with its folder": ({}, LISTS_GUIDES, _swaps_pad),
    "a launch script goes": (LIBRARY, "pipeline.launchers._launchers", _deleted("train.sh")),
    "a tsconfig changes": ({**TS, "packages/web/tsconfig.json": TSCONFIG.format("old")}, WALKS, _aliases("new")),
    "a tsconfig changes after the walk": ({**TS, "packages/web/tsconfig.json": TSCONFIG.format("old")}, RESOLVES, _aliases("new")),
    "a tsconfig comes": (TS, WALKS, _aliases("new")),
    "a tsconfig comes after the walk": (TS, RESOLVES, _aliases("new")),
    "a tsconfig goes": ({**TS, "packages/web/tsconfig.json": TSCONFIG.format("old")}, WALKS, _deleted("packages/web/tsconfig.json")),
    "a tsconfig goes after the walk": (
        {**TS, "packages/web/tsconfig.json": TSCONFIG.format("old")},
        RESOLVES,
        _deleted("packages/web/tsconfig.json"),
    ),
    "a package goes": (PACKAGES, WALKS, _deleted("packages/lib/package.json")),
    "a package goes after the walk": (PACKAGES, RESOLVES, _deleted("packages/lib/package.json")),
    # sources: the edited file itself, one that it imports, and one that is only asked for
    "a source file changes": ({}, PARSES, _named("pad/m1.py", "def other():\n    return 1\n")),
    "a source file goes": ({}, PARSES, _deleted("pad/m1.py")),
    "an imported file changes": ({}, PARSES, _named("pad/m7.py", "def f8():\n    return 7\n")),
    "an imported file goes": ({}, PARSES, _deleted("pad/m7.py")),
    "a compiled module goes": (COMPILED, "pipeline.import_resolver._maybe_submodule", _deleted("pad/_speed.so")),
    # these keep their old times
    "its folder is moved in": ({**EXTENDS, ".gitignore": ""}, WALKS, _moves_in),
    "its folder is replaced": ({**EXTENDS, GENERATED: BELOW.format("old")}, WALKS, _moves_in),
    "a link leads to its folder": (
        {**EXTENDS, "packages/web/given/tsconfig.json": BELOW.format("new")},
        WALKS,
        lambda repo: _link(repo, "packages/web/.gen", "given"),
    ),
    "what it extends goes": ({**EXTENDS, GENERATED: BELOW.format("old")}, WALKS, _deleted(GENERATED)),
}


AN_UPDATE, A_FULL_BUILD, BACK = "an update", "a full build", ", and back"
# Here the build is a right one by itself: the change came before a stage asked for the file, or after the last one had
# its answer, or no stage of an update took anything from the file. A package.json is none of these: every build asks it
# what the package gives its users.
IN_TIME = {
    *(
        (name, run)
        for name in ("a guide changes", "a guide goes before it is listed", "a launch script goes")
        for run in (AN_UPDATE, A_FULL_BUILD)
    ),
    # a build lists the files once, so no stage has seen a guide that comes later and is gone again
    *((name, run + BACK) for name in ("a guide comes", "a guide comes with its folder") for run in (AN_UPDATE, A_FULL_BUILD)),
    # a full build resolves the imports of all files, by the aliases that it reads once. An update does so for the files it
    # reads again only: the others get the new aliases from the next one. One that comes, and that git does not ignore, is a
    # file of the graph itself: from the next one on, as the files were listed before
    *((name, A_FULL_BUILD) for name in ("a tsconfig changes", "a tsconfig changes after the walk", "its folder is replaced")),
    *((name, A_FULL_BUILD) for name in WHILE_IT_RUNS if name.startswith(("a link", "what it"))),
    *((name, AN_UPDATE + BACK) for name in ("an imported file changes", "an imported file goes")),
    # an update reads the edited file before it parses, to compare its names, and every later stage gets that same text
    *((name, AN_UPDATE + BACK) for name in ("a source file changes", "a source file goes")),
    *(("a compiled module goes", run) for run in (AN_UPDATE, A_FULL_BUILD)),
    ("an imported file changes", A_FULL_BUILD),
}


_Result = tuple[bool, tuple[str, ...], tuple[str, ...]]


def _builds(repo: Repo, folder: Path, frontend: bool) -> Callable[..., _Result]:
    """Builds the repository into a folder of the given name, and tells whether it was a full build in place of an update,
    and what the graph holds."""

    def build(name: str, *options: str) -> _Result:
        db = folder / name / "graph.db"
        sides = ["--repo", str(repo.path), *(["--frontend", str(repo.path)] if frontend else [])]
        result = CliRunner().invoke(cli, ["build", *sides, "--db", str(db), "--verbose", *options])
        assert result.exit_code == 0, result.output
        graph = load_graph(graph_dir(db))
        full = "falling back" in result.output or ("--incremental" in options and "Incremental build complete" not in result.output)
        return full, tuple(sorted(map(repr, graph.iter_nodes()))), tuple(sorted(map(repr, graph.iter_edges())))

    return build


SIDE = 'import { f } from "@/a"\n\nexport function side(): string {\n  return f()\n}\n'


EDITED = "from pad import _speed\nfrom pad.m7 import f7\n\nHANDLERS = {'a': _speed}\n\n\ndef run():\n    return f7()\n"


def _edit(repo: Repo, files: dict[str, str], n: int) -> None:
    """A file that no other one reads, so that an update has no reason of its own to look at the others."""
    frontend = TS.items() <= files.items()
    repo.write(SIDE_FILE if frontend else "pad/m1.py", (SIDE if frontend else EDITED) + "\n" * n)


def _start(repo: Repo, files: dict[str, str]) -> None:
    for path, text in {
        **files,
        SIDE_FILE: SIDE,
        **{f"pad/m{n}.py": f"def f{n}():\n    return {n}\n" for n in range(9)},
        "pad/m1.py": EDITED,
        "pad/run.py": "from pad.m7 import f7\n\nprint(f7())\n",  # one that is alive: a guide can call it legacy
    }.items():
        repo.write(path, text)
    repo.commit("base")


def _put_back(repo: Repo, saved: Path) -> None:
    for path in repo.path.iterdir():
        if path.name != ".git":
            shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
    shutil.copytree(saved, repo.path, symlinks=True, dirs_exist_ok=True)


@pytest.fixture(scope="module")
def starting_graphs() -> dict[tuple[tuple[tuple[str, str], ...], bool], _Result]:
    """Only the reference rows from before the change. Each update and its fresh build have their own databases."""
    return {}


@pytest.mark.parametrize("name", WHILE_IT_RUNS)
@pytest.mark.parametrize("run", [AN_UPDATE, AN_UPDATE + BACK, A_FULL_BUILD, A_FULL_BUILD + BACK])
def test_what_happens_to_a_project_file_while_the_stages_run_is_seen_by_the_next_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, run: str, starting_graphs
) -> None:
    files, stage, change = WHILE_IT_RUNS[name]
    update, back = run.startswith(AN_UPDATE), run.endswith(BACK)
    repo = Repo(tmp_path / "repo")
    _start(repo, files)
    build = _builds(repo, tmp_path, frontend=TS.items() <= files.items())
    if update:
        build("kept")
        _edit(repo, files, 1)
    _prepared(repo)
    key = tuple(files.items()), update  # the update cases also have the edit of one newline
    if key not in starting_graphs:
        starting_graphs[key] = build("before")
    before, saved = starting_graphs[key], tmp_path / "saved"
    if back:
        shutil.copytree(repo.path, saved, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    module, _, function = stage.rpartition(".")
    asked, done = getattr(importlib.import_module(module), function), []

    def changes_once(*args, **named):
        first = asked(*args, **named) if stage == LISTS_GUIDES else None
        if not done:
            change(repo)
            done.append(name)
        return asked(*args, **named) if first is None else first

    with monkeypatch.context() as patch:
        patch.setattr(stage, changes_once)
        during = build("kept", *(["--incremental"] if update else []))
    assert done and any((SIDE_FILE if TS.items() <= files.items() else "pad/m1.py") in node for node in before[1])
    if back:  # what some stages saw is gone again
        _put_back(repo, saved)
    after, fresh = build("kept", "--incremental"), build("fresh")
    assert after[1:] == fresh[1:]
    assert (during[1:] == fresh[1:]) == ((name, run) in IN_TIME)
    assert back == (fresh[1:] == before[1:])
    repo.write("pad/m2.py", "x = 1\n")
    assert not build("kept", "--incremental")[0]  # looked at once more, not every time


GO = {
    "go.mod": "module shop\n",
    "tax/tax.go": "package tax\n\nfunc Rate() int {\n\treturn 7\n}\n",
    "main.go": 'package main\n\nimport "shop/tax"\n\nfunc main() {\n\ttax.Rate()\n}\n',
}
C = {
    "Makefile": "install:\n\tinstall -m 644 tax.h $(PREFIX)/include\n",
    "tax.h": "int rate(void);\n",
    "tax.c": '#include "tax.h"\n\nint rate(void) {\n    return 7;\n}\n',
}


@pytest.mark.parametrize(
    ("files", "gone", "stage"),
    [
        pytest.param(GO, "go.mod", "pipeline.languages.go._module_paths", id="go.mod"),
        pytest.param(C, "Makefile", "pipeline.languages.cfamily_builds.Builds.__init__", id="Makefile"),
    ],
)
def test_a_build_that_lists_folders_notes_a_file_that_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str], gone: str, stage: str
) -> None:
    repo = Repo(tmp_path / "repo")
    _start(repo, files)
    build = _builds(repo, tmp_path, frontend=False)
    owner, _, function = stage.rpartition(".")
    holder = pkgutil.resolve_name(owner)
    asked, back = getattr(holder, function), []

    def without_it(*args):
        (repo.path / gone).unlink()
        try:
            return asked(*args)
        finally:
            repo.write(gone, files[gone])
            back.append(gone)

    with monkeypatch.context() as patch:
        patch.setattr(holder, function, without_it)
        without = build("kept")
    assert back
    after, fresh = build("kept", "--incremental"), build("fresh")
    assert after[1:] == fresh[1:] != without[1:]


@pytest.mark.parametrize("held", [True, False], ids=["in git", "not in git"])
def test_a_tool_that_writes_the_same_settings_in_every_build_costs_no_full_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    repo, files, writes = Repo(tmp_path / "repo"), {**TS, "packages/web/tsconfig.json": TSCONFIG.format("old")}, _aliases("old")
    _start(repo, files if held else TS)
    walk = importlib.import_module("pipeline.ts_file_walker").source_files
    monkeypatch.setattr(WALKS, lambda *args, **named: (writes(repo), walk(*args, **named))[1])
    build, full = _builds(repo, tmp_path, frontend=True), []
    build("kept")
    for n in range(1, 4):
        _edit(repo, files, n)
        full.append(build("kept", "--incremental")[0])
    assert not any(full[1:])  # the first build had nothing to compare the file with
    assert build("kept", "--incremental")[1:] == build("fresh")[1:]


def test_settings_behind_a_link_that_leads_out_are_no_change(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    _start(repo, {**EXTENDS, ".gitignore": ""})
    (tmp_path / "given").mkdir()
    (tmp_path / "given" / "tsconfig.json").write_text(BELOW.format("new"))
    _link(repo, "packages/web/.gen", str(tmp_path / "given"))
    repo.commit("a link")
    build = _builds(repo, tmp_path, frontend=True)
    build("kept")
    _edit(repo, EXTENDS, 1)
    assert not build("kept", "--incremental")[0]


def test_a_file_that_gits_list_cannot_name_did_not_come_later() -> None:
    listed = {"src/a.py", "Base.json", "web/.Gen/", "linked", "Caf\u00e9/a.json"}
    for name in ("src/a.py", "base.json", "web/.gen/tsconfig.json", "web/../x.json", "linked/tsconfig.json", "cafe\u0301/a.json"):
        assert _was_listed(name, listed), name
    assert not _was_listed("src/tsconfig.json", listed) and not _was_listed("web/tsconfig.json", listed)


@pytest.mark.parametrize(
    ("name", "stage"),
    [
        pytest.param("packages/web/tsconfig.json", PARSES, id="settings that no stage of this update reads"),
        pytest.param("packages/web/tsconfig.json", RESOLVES, id="settings"),
        pytest.param("pad/AGENTS.md", "pipeline.community.folder_purposes", id="a guide"),
    ],
)
def test_a_project_file_that_becomes_a_link_out_during_a_build_is_not_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, stage: str
) -> None:
    repo, files = Repo(tmp_path / "repo"), {**TS, **GUIDE, "packages/web/tsconfig.json": TSCONFIG.format("old")}
    _start(repo, files)
    build = _builds(repo, tmp_path, frontend=True)
    build("kept")
    secret, project_file = tmp_path / "secret", repo.path / name
    secret.write_text("{}\n")
    module, _, function = stage.rpartition(".")
    asked, read, opened = getattr(importlib.import_module(module), function), Path.read_bytes, []

    def noted(path: Path) -> bytes:
        opened.append(path.resolve())
        return read(path)

    def swapped(*args):
        if not project_file.is_symlink():
            project_file.unlink()
            project_file.symlink_to(secret)
        return asked(*args)

    repo.write("pad/m1.py", EDITED + "\n")
    if stage == RESOLVES:
        _edit(repo, files, 1)
    with monkeypatch.context() as patch:
        patch.setattr(stage, swapped)
        patch.setattr(Path, "read_bytes", noted)
        assert not build("kept", "--incremental")[0]
    assert project_file.is_symlink() and opened and secret.resolve() not in opened
    after, fresh = build("kept", "--incremental"), build("fresh")
    assert after[1:] == fresh[1:]
