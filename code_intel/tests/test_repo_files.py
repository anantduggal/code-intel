"""Every repository file that decides something in a graph is known to the next update: a source file, or one a stage
looked for through ``pipeline.repo_files``."""

from __future__ import annotations

import os
import subprocess
import sys
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.freshness.revisions import graph_dir
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.tests.differential import Repo
from pipeline.fingerprint import BuildManifest
from pipeline.languages import load_plugins
from pipeline.repo_files import LookedFor, RepoReads, look_for, noted, noting_reads
from pipeline.scan import LINKED

ROOT = Path(__file__).parents[2]
FILES = {
    "pyproject.toml": '[project]\nname = "shop"\nversion = "1"\n\n[project.scripts]\nshop = "shop.cli:main"\n',
    "AGENTS.md": "# Shop\n\nSells things.\n",
    "Dockerfile": 'FROM python:3.12\nCMD ["python", "tools/run.py"]\n',
    ".github/workflows/ci.yml": "jobs:\n  test:\n    steps:\n      - run: python tools/run.py\n",
    "tools/run.py": "print(1)\n",
    "shop/__init__.py": "",
    "shop/_speedups.pyx": "",
    "shop/cli.py": "from shop import _speedups, missing\nfrom shop.stubbed import made\n\n\ndef main():\n    return made()\n",
    "shop/stubbed.py": "globals()['made'] = int\n",
    "shop/stubbed.pyi": "def made() -> int: ...\n",
    "plugins/pay/setup.py": "from setuptools import setup\n\nsetup(name='pay', packages=['pay'])\n",
    "plugins/pay/pay/__init__.py": "def pay():\n    return 1\n",
    "native/Makefile": "install: twice.h\n\tinstall twice.h /usr/include\n",
    "native/twice.h": "int twice(int x);\n",
    "native/twice.c": '#include "twice.h"\nint twice(int x) { return 2 * x; }\n',
    "go.mod": "module example.com/x\n\ngo 1.22\n",
    "a/a.go": "package a\n\nfunc F() int { return 1 }\n",
    "Cargo.toml": '[package]\nname = "x"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/main.rs": "fn main() {}\n",
    "pnpm-workspace.yaml": "packages:\n  - packages/*\n",
    "packages/web/package.json": '{"name": "@shop/web", "dependencies": {"next": "15", "@shop/ui": "*"}}\n',
    "packages/ui/package.json": '{"name": "@shop/ui", "version": "1.0.0", "main": "index.ts"}\n',
    "packages/ui/index.ts": "export function g(): number {\n  return 2\n}\n",
    "packages/web/tsconfig.json": '{"extends": "./base.json", "compilerOptions": {"paths": {"@/*": ["./*"]}}}\n',
    "packages/web/base.json": "{}\n",
    "packages/web/app/page.tsx": (
        'import { f } from "@/lib"\nimport { g } from "@shop/ui"\n\nexport default function Page() {\n  return f() + g()\n}\n'
    ),
    "packages/web/lib.ts": "export function f(): number {\n  return 1\n}\n",
}


# The functions that list folders, each naming what it looks for (or finding only source files). A new one belongs here
# once it calls ``look_for`` or ``look_for_module``: a file it would find later is seen only by the name noted.
LISTS_FOLDERS = {
    "pipeline/scan.py:held",  # the TypeScript API modules: of what the disk shows, only what git holds
    "pipeline/import_resolver.py:beside",  # once a package; ``_maybe_submodule``, which alone asks it, notes each name
    "pipeline/languages/cfamily.py:names_in",  # C headers, and the build files cfamily_builds names
    "pipeline/languages/go.py:_module_paths",
    "pipeline/scan.py:files_named",  # AGENTS.md, for the two stages that look for it
    "pipeline/ts_modules.py:_layout",
}


# The functions that touch other files without the helper. The walk sizes every tracked file and runs in every update, the
# recorder takes states, and the build reads its configuration before it starts. The others ask the helper for the file first.
TOUCHES_FILES = {
    "pipeline/file_state.py:stamp",
    "pipeline/file_state.py:file_state",
    "pipeline/file_walker.py:count_lines",
    "pipeline/file_walker.py:walk_repo",
    "pipeline/fingerprint.py:source_states",  # the watcher itself: whether a name asked for is a folder that git does not list
    "pipeline/frameworks/stage.py:repo_sections",
    "pipeline/languages/cfamily.py:read",
    "pipeline/languages/of_file.py:_program_of",  # the first line of a file without an ending, asked in every walk and every update
    "pipeline/languages/of_file.py:ask",
    "pipeline/repo_files.py:read_small",  # how big it is, once the helper has said that it is there
    "pipeline/scan.py:build_scan_context",
    "pipeline/tsconfig.py:config_at",  # whether "extends" names a folder
}


def _in_a_glob() -> bool:
    """Whether a glob asks. On its way it lists a folder or asks for the next one by name, which differs between Python
    versions: both are the listing of folders."""
    frame = sys._getframe()
    while frame is not None:
        if frame.f_code.co_name in ("glob", "iglob", "rglob") and "/pipeline/" not in frame.f_code.co_filename:
            return True
        frame = frame.f_back
    return False


class _Seen:
    """What a build asked the file system about under one repository: path -> the pipeline functions that asked."""

    def __init__(self, repo: Path) -> None:
        self.repo = str(repo.resolve())
        self.files: dict[str, set[str]] = {}
        self.listings: set[str] = set()

    def _where(self) -> str:
        stack = traceback.extract_stack()
        # The directory of words reads each file that git lists, and none decides anything in the graph. No update has to watch them: a row
        # has the stamp of its file, so a question sees by itself which one changed (test_files_of_a_word.py, "an edit in a stub").
        if any(f.filename.endswith("/code_intel/skills/words.py") for f in stack):
            return ""
        frames = [f for f in stack if "/pipeline/" in f.filename and not f.name.startswith("<")]
        where = [f"{Path(f.filename).relative_to(ROOT)}:{f.name}" for f in frames]
        while where and where[-1] in ("pipeline/scan.py:read_file", "pipeline/scan.py:leads_out"):  # for the stage that calls it
            where.pop()
        return where[-1] if where else ""

    def ask(self, path: object, listing: bool = False) -> None:
        if not isinstance(path, str | os.PathLike):
            return
        full = os.path.realpath(os.path.dirname(os.path.abspath(path))) + "/" + os.path.basename(os.path.abspath(path))
        if (full != self.repo and not full.startswith(self.repo + "/")) or full.startswith(self.repo + "/.git/"):
            return
        where = self._where()
        listing = listing or _in_a_glob()
        if not where or where == "pipeline/scan.py:under_link":  # asks of every listed file whether it is a link
            return
        if listing:
            self.listings.add(where)
        elif not os.path.isdir(full):
            self.files.setdefault(full[len(self.repo) + 1 :], set()).add(where)


_watching: list[_Seen] = []
_opened: list[str] = []  # every file opened, while a test asks for it
_noting_opened = False


def _hook(event: str, args: tuple[object, ...]) -> None:
    if _noting_opened and event == "open" and isinstance(args[0], str):
        _opened.append(os.path.realpath(args[0]))
    if _watching and event in ("open", "os.listdir", "os.scandir"):
        watcher = _watching.pop()  # asking where the call came from opens files itself
        try:
            watcher.ask(args[0], listing=event != "open")
        finally:
            _watching.append(watcher)


sys.addaudithook(_hook)  # it cannot be removed; it does nothing outside _watch


@contextmanager
def _watch(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Seen]:
    seen = _Seen(repo)

    def watched(name: str):
        original = getattr(os, name)

        def call(path, *args, **kwargs):
            _hook("open", (path,))  # asking whether a file is there raises no audit event
            return original(path, *args, **kwargs)

        return call

    with monkeypatch.context() as patch:
        for name in ("stat", "lstat"):
            patch.setattr(os, name, watched(name))
        _watching.append(seen)
        try:
            yield seen
        finally:
            _watching.clear()


def test_no_stage_reads_a_repository_file_the_next_update_does_not_watch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, db = Repo(tmp_path / "repo"), tmp_path / "out" / "graph.db"
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("base")
    with _watch(repo.path, monkeypatch) as seen:
        result = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db)])
    assert result.exit_code == 0, result.output
    manifest = BuildManifest.load(graph_dir(db))
    assert manifest is not None and manifest.read_files is not None
    known = manifest.read_files
    unnoted = {path: who for path, who in seen.files.items() if path not in known and not manifest.looked_for.includes(path)}
    assert unnoted == {}
    others = {path: who for path, who in seen.files.items() if not any(plugin.owns(path) for plugin in load_plugins())}
    direct = {
        path: past
        for path, who in others.items()
        if (past := {w for w in who if not w.startswith("pipeline/repo_files.py:")} - TOUCHES_FILES)
    }
    assert direct == {}  # a noted name read past the helper may be noted for the wrong kind of stage
    assert seen.listings <= LISTS_FOLDERS
    assert {"pyproject.toml", "AGENTS.md", "go.mod", "Cargo.toml", "packages/web/base.json"} <= known.keys()  # they were read
    settings = ("package.json", "tsconfig.json", "pnpm-workspace.yaml", "packages/web/base.json")
    assert {path for path in settings if manifest.looked_for.links.reads(path)} == set()  # else each edit of one is a full build
    assert all(manifest.looked_for.ts_imports.reads(path) for path in settings)
    installs = ("pyproject.toml", "setup.py", "setup.cfg")
    assert {path for path in installs if manifest.looked_for.links.reads(path)} == set()  # an edit of one is compared by its answers
    assert all(manifest.looked_for.python.reads(path) for path in installs) and manifest.looked_for.python_names == {"shop", "pay"}


def test_what_was_looked_for_is_found_by_name_ending_or_module() -> None:
    looked_for = LookedFor({"setup.py"}, {".sh"}, {"shop/_speedups", "native"})
    assert looked_for.reads("setup.py") and looked_for.reads("plugins/pay/setup.py") and looked_for.reads("bin/run.sh")
    assert not looked_for.reads("shop/my_setup.py")
    there = looked_for.asks_whether_exists
    assert there("shop/_speedups.pyx") and there("shop/_speedups/data.json") and there("native.cpython-312.so")
    assert not looked_for.reads("shop/_speedups.pyx")  # only its being there counts
    assert not there("shop/_speedups_old.pyx") and not there("other/_speedups.pyx") and not there("README.md")
    assert not LookedFor().asks_whether_exists("setup.py")


def test_a_name_is_looked_for_as_a_mac_finds_it() -> None:
    @noting_reads
    def build() -> RepoReads:
        look_for("Caf\u00e9.def")
        return noted()

    assert build().reads("native/cafe\u0301.def")


def test_an_update_does_what_the_changed_file_needs(tmp_path: Path) -> None:
    changes = [
        ("README.md", "# Shop\n", None),
        ("AGENTS.md", "# Shop\n\nSells other things.\n", "Recomputing graph-global stages"),
        ("tools/new.sh", "python tools/run.py\n", "Recomputing graph-global stages"),
        ("plugins/pay/setup.py", "from setuptools import setup\n\nsetup(name='pay', packages=['pay', 'old'])\n", "which decides links"),
        ("plugins/new/pyproject.toml", '[project]\nname = "new"\n', "which decides links"),
        ("shop/missing.pyx", "", "which decides links"),
        ("shop/_speedups.pyx", "# edited\n", None),
    ]
    repo, build = Repo(tmp_path / "repo"), ["build", "--repo", str(tmp_path / "repo"), "--db", str(tmp_path / "out/graph.db")]
    for name, body in FILES.items():
        if name.split("/")[0] in ("pyproject.toml", "AGENTS.md", "Dockerfile", "tools", "shop", "plugins"):
            repo.write(name, body)
    repo.commit("base")
    assert CliRunner().invoke(cli, build).exit_code == 0
    for path, text, says in changes:
        repo.write(path, text)
        repo.commit("change")
        output = CliRunner().invoke(cli, [*build, "--incremental", "--verbose"]).output
        said = [line for line in ("Recomputing graph-global stages", "which decides links") if line in output]
        assert said == ([says] if says else []), (path, output)
        assert ("falling back to full build" in output) == (says == "which decides links"), path


#: the files of FILES that a stage looks for by name, and three that FILES has no need of
PROJECT_FILES = {
    **{
        path: FILES[path]
        for path in (
            "pyproject.toml",
            "AGENTS.md",
            "plugins/pay/setup.py",
            "go.mod",
            "Cargo.toml",
            "pnpm-workspace.yaml",
            "packages/web/package.json",
            "packages/web/tsconfig.json",
            "packages/web/base.json",
        )
    },
    "setup.cfg": "[options.entry_points]\nconsole_scripts =\n    shop = shop.cli:main\n",
    "asv.conf.json": '{"benchmark_dir": "shop"}\n',
    ".code-intel.toml": '[dead_code]\nroots = ["pay"]\n',
}
#: those of them that are looked for only where another one stands, and so not where all go at once: a config that ``tsconfig.json`` names, and the
#: workspaces of pnpm beside a ``package.json``
ASKED_BESIDE = {"packages/web/base.json", "pnpm-workspace.yaml"}
LEAVES = f"Not read, {LINKED}: "


def _build_graph(repo: Repo, db: Path) -> tuple[list[str], KnowledgeGraph]:
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--verbose"])
    assert result.exit_code == 0, result.output
    named = [path for line in result.output.splitlines() if LEAVES in line for path in line.strip().removeprefix(LEAVES).split(", ")]
    return named, load_graph(graph_dir(db))


def _content(graph: KnowledgeGraph) -> tuple[list[str], list[str]]:
    return sorted(repr(n) for n in graph.iter_nodes()), sorted(repr(e) for e in graph.iter_edges())


@pytest.mark.parametrize(
    "paths",
    [sorted(PROJECT_FILES.keys() - ASKED_BESIDE), sorted(ASKED_BESIDE)],
    ids=["each that is looked for by itself", "those that another file leads to"],
)
def test_a_project_file_behind_a_link_out_is_as_good_as_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, paths: list[str]) -> None:
    repo = Repo(tmp_path / "repo")
    for name, text in FILES.items():
        if name not in paths:
            repo.write(name, text)
    repo.commit("base")
    named, absent = _build_graph(repo, tmp_path / "absent" / "graph.db")
    assert named == []
    outside = {path: tmp_path / "outside" / path for path in paths}
    for path, target in outside.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(PROJECT_FILES[path])
        (repo.path / path).parent.mkdir(parents=True, exist_ok=True)
        (repo.path / path).symlink_to(target)
    monkeypatch.setattr(sys.modules[__name__], "_noting_opened", True)
    for state in ("not in git", "in git"):
        if state == "in git":
            repo.commit("links")
        _opened.clear()
        named, linked = _build_graph(repo, tmp_path / state / "graph.db")
        assert {os.path.realpath(target) for target in outside.values()}.isdisjoint(_opened), state
        assert sorted(named) == paths, state  # each was looked for, and is named
        assert _content(linked) == _content(absent), state


@pytest.mark.parametrize("held", [True, False], ids=["in git", "not in git"])
def test_where_linked_project_files_lead_is_asked_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: bool) -> None:
    """Every stage asked git for every such file: 160 packages with links to one shared file cost 653 calls, now 13."""
    repo, db, packages = Repo(tmp_path / "repo"), tmp_path / "out" / "graph.db", 20
    repo.write("shared/tsconfig.json", '{"compilerOptions": {"strict": true}}\n')
    repo.write("shared/setup.py", "from setuptools import setup\n\nsetup(name='x')\n")
    for n in range(packages):
        repo.write(f"packages/p{n}/package.json", f'{{"name": "p{n}"}}\n')
        repo.write(f"packages/p{n}/main.ts", "export const x = 1\n")
        repo.write(f"packages/p{n}/main.py", "x = 1\n")
    repo.commit("base")

    def git_calls(*mode: str) -> int:
        asked.clear()
        result = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--verbose", *mode])
        assert result.exit_code == 0, result.output
        assert ("Incremental build complete" in result.output) == bool(mode), result.output
        return len(asked)

    asked: list[object] = []
    run = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda *args, **options: asked.append(args) or run(*args, **options))
    without = git_calls()
    repo.write("packages/p1/main.py", "x = 2\n")
    updating = git_calls("--incremental")
    for n in range(packages):
        for name in ("tsconfig.json", "setup.py"):
            (repo.path / f"packages/p{n}/{name}").symlink_to(f"../../shared/{name}")
    if held:
        repo.commit("links")
    may = 5 if held else 2 * packages + 5  # git is asked about a file that it does not hold when a stage comes to it
    assert git_calls() <= without + may
    repo.write("packages/p1/main.py", "x = 3\n")
    assert git_calls("--incremental") <= updating + may


def test_a_base_config_outside_the_repository_is_named_and_not_read(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    for name, text in FILES.items():
        repo.write(name, text)
    repo.write("packages/web/tsconfig.json", '{"extends": "../../../base.json"}\n')
    repo.commit("base")
    (tmp_path / "base.json").write_text('{"compilerOptions": {"paths": {"@/*": ["./*"]}}}\n')
    named, graph = _build_graph(repo, tmp_path / "out" / "graph.db")
    assert named == ["../base.json"]
    (tmp_path / "base.json").unlink()
    assert _content(graph) == _content(_build_graph(repo, tmp_path / "absent" / "graph.db")[1])


#: source text beside what the sample repository holds, each at a place where a stage could come across it
NOT_HELD = {
    "shop/new.py": "def JOINS():\n    return 1\n",  # the one that joins git later on
    "shop/plain.pyi": "def other() -> int: ...  # MARK\n",
    "native/new.c": "int MARK(void) { return 1; }\n",
    "native/rows.def": "twice,  /* MARK */\n",
    "a/new.go": "package a\n\nfunc MARK() int { return 1 }\n",
    "src/new.rs": "pub fn MARK() {}\n",
    "packages/web/new.ts": "export const MARK = 1\n",
    "scratch/setup.py": "KEY = 'MARK'\n",  # a name that a stage looks for, at a place where none does
    "scratch/next.config.js": "module.exports = { key: 'MARK' }\n",
    "packages/app/src/api/new.ts": "export function MARK() {\n  return fetch('/v1/MARK')\n}\n",
}


@pytest.mark.parametrize("frontend", [True, False], ids=["with --frontend", "alone"])
def test_a_build_opens_no_source_file_that_git_ignores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, frontend: bool) -> None:
    """Such a file can hold a key. A generated project file is read, for the paths it gives, and nothing of its text is
    kept."""
    repo, db = Repo(tmp_path / "repo"), tmp_path / "out" / "graph.db"
    generated = {
        "packages/web/.gen/tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["./*"]}}}  // MARK\n',
        "plugins/new/pyproject.toml": '[project]\nname = "new"\ndescription = "MARK"\n',
    }
    for path, text in FILES.items():
        repo.write(path, text)
    repo.write("shop/plain.py", "x = 1\n")
    repo.write("shop/asks.py", "from shop import new\nfrom shop.plain import other\n\n\ndef ask():\n    return other(new)\n")
    repo.write("packages/web/tsconfig.json", '{"extends": "./.gen/tsconfig.json"}\n')
    repo.write("native/table.c", 'int twice(int x);\nint (*table[])(int) = {\n#include "rows.def"\n};\n')
    repo.write("plugins/new/new.py", "x = 1\n")
    repo.write(".gitignore", "".join(f"/{path}\n" for path in [*NOT_HELD, *generated]))
    repo.commit("base")
    for path, text in {**NOT_HELD, **generated}.items():
        repo.write(path, text)
    monkeypatch.setattr(sys.modules[__name__], "_noting_opened", True)
    options = ["--frontend", str(repo.path)] if frontend else []
    root = os.path.realpath(repo.path)
    not_held = set(NOT_HELD)
    changes = {  # what follows on each step, and the file that joins or leaves git by it
        "full": None,
        "update": "shop/new.py",
        "a module joins git": "shop/new.py",
        "it leaves": "native/rows.def",
        "a text joins git": "native/rows.def",
        "that leaves": None,
        "all are edited": None,
    }
    for step, path in changes.items():
        update = step != "full"
        mode = ["--verbose", "--incremental"] if update else ["--verbose"]
        _opened.clear()
        result = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), *options, *mode])
        assert result.exit_code == 0, result.output
        assert ("Incremental build complete" in result.output) == update, step
        opened = {os.path.relpath(path, root) for path in _opened}
        assert opened & not_held == set(), step
        assert update or "packages/web/.gen/tsconfig.json" in opened
        repo.write("shop/plain.py", f"x = {len(step)}\n")
        stored = b"".join(f.read_bytes() for f in graph_dir(db).rglob("*") if f.is_file())
        assert b"MARK" not in stored, step
        if step in ("full", "update", "a module joins git"):  # nothing is promised of the space it had in a database that is updated
            assert (b"JOINS" in stored) == (step == "a module joins git"), step
        if path in not_held:
            repo.git("add", "-f", path)
            not_held.remove(path)
        elif path is not None:
            repo.git("rm", "-q", "--cached", path)
            not_held.add(path)
        elif step == "that leaves":
            for name, text in NOT_HELD.items():
                repo.write(name, text + "\n")
