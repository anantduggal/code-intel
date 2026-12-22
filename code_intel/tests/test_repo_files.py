"""Every repository file that decides something in a graph is known to the next update: a source file, or one a stage
looked for through ``pipeline.repo_files``."""

from __future__ import annotations

import os
import sys
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.freshness.revisions import graph_dir
from code_intel.tests.differential import Repo
from pipeline.fingerprint import BuildManifest
from pipeline.languages import load_plugins
from pipeline.repo_files import LookedFor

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
    "packages/web/package.json": '{"name": "@shop/web", "dependencies": {"next": "15"}}\n',
    "packages/web/tsconfig.json": '{"extends": "./base.json", "compilerOptions": {"paths": {"@/*": ["./*"]}}}\n',
    "packages/web/base.json": "{}\n",
    "packages/web/app/page.tsx": 'import { f } from "@/lib"\n\nexport default function Page() {\n  return f()\n}\n',
    "packages/web/lib.ts": "export function f(): number {\n  return 1\n}\n",
}


# The functions that list folders, each naming what it looks for (or finding only source files). A new one belongs here
# once it calls ``look_for`` or ``look_for_module``: a file it would find later is seen only by the name noted.
LISTS_FOLDERS = {
    "pipeline/scan.py:held",  # the TypeScript API modules: of what the disk shows, only what git holds
    "pipeline/import_resolver.py:_maybe_submodule",
    "pipeline/languages/cfamily.py:names_in",  # C headers, and the build files cfamily_builds names
    "pipeline/languages/go.py:_module_paths",
    "pipeline/scan.py:_entries",  # for as_on_disk, which is given the name
    "pipeline/scan.py:files_named",  # AGENTS.md, for the two stages that look for it
    "pipeline/ts_file_walker.py:_discover_packages",
    "pipeline/ts_import_resolver.py:_build_workspace_index",
}


# The functions that touch other files without the helper. The walk sizes every tracked file and runs in every update, the
# recorder takes states, and the build reads its configuration before it starts. The others ask the helper for the file first.
TOUCHES_FILES = {
    "pipeline/file_state.py:_stamp",
    "pipeline/file_state.py:file_state",
    "pipeline/file_walker.py:count_lines",
    "pipeline/file_walker.py:walk_repo",
    "pipeline/frameworks/stage.py:repo_sections",
    "pipeline/languages/cfamily.py:read",
    "pipeline/launchers.py:_read",
    "pipeline/package_names.py:read_small",
    "pipeline/scan.py:as_on_disk",  # how the disk spells a name before git is asked about it
    "pipeline/scan.py:build_scan_context",
    "pipeline/ts_import_resolver.py:_read_tsconfig",  # whether "extends" names a folder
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
        frames = [f for f in traceback.extract_stack() if "/pipeline/" in f.filename and not f.name.startswith("<")]
        where = [f"{Path(f.filename).relative_to(ROOT)}:{f.name}" for f in frames]
        while where and where[-1] == "pipeline/scan.py:read_file":  # it reads for the stage that calls it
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


def _hook(event: str, args: tuple[object, ...]) -> None:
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


def test_what_was_looked_for_is_found_by_name_ending_or_module() -> None:
    looked_for = LookedFor({"setup.py"}, {".sh"}, {"shop/_speedups", "native"})
    assert looked_for.reads("setup.py") and looked_for.reads("plugins/pay/setup.py") and looked_for.reads("bin/run.sh")
    assert not looked_for.reads("shop/my_setup.py")
    there = looked_for.asks_whether_exists
    assert there("shop/_speedups.pyx") and there("shop/_speedups/data.json") and there("native.cpython-312.so")
    assert not looked_for.reads("shop/_speedups.pyx")  # only its being there counts
    assert not there("shop/_speedups_old.pyx") and not there("other/_speedups.pyx") and not there("README.md")
    assert not LookedFor().asks_whether_exists("setup.py")


@pytest.mark.parametrize(
    ("path", "text", "says"),
    [
        ("README.md", "# Shop\n", None),
        ("AGENTS.md", "# Shop\n\nSells other things.\n", "Recomputing graph-global stages"),
        ("tools/new.sh", "python tools/run.py\n", "Recomputing graph-global stages"),
        ("plugins/pay/setup.py", "from setuptools import setup\n\nsetup(name='pay', packages=['pay', 'old'])\n", "which decides links"),
        ("plugins/new/pyproject.toml", '[project]\nname = "new"\n', "which decides links"),
        ("shop/missing.pyx", "", "which decides links"),
        ("shop/_speedups.pyx", "# edited\n", None),
    ],
)
def test_an_update_does_what_the_changed_file_needs(tmp_path: Path, path: str, text: str, says: str | None) -> None:
    repo, build = Repo(tmp_path / "repo"), ["build", "--repo", str(tmp_path / "repo"), "--db", str(tmp_path / "out/graph.db")]
    for name, body in FILES.items():
        if name.split("/")[0] in ("pyproject.toml", "AGENTS.md", "Dockerfile", "tools", "shop", "plugins"):
            repo.write(name, body)
    repo.commit("base")
    assert CliRunner().invoke(cli, build).exit_code == 0
    repo.write(path, text)
    repo.commit("change")
    output = CliRunner().invoke(cli, [*build, "--incremental", "--verbose"]).output
    said = [line for line in ("Recomputing graph-global stages", "which decides links") if line in output]
    assert said == ([says] if says else []), output
    assert ("falling back to full build" in output) == (says == "which decides links")
