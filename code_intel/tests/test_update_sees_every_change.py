"""An update reads every source file that changed, also one git does not report or reports in another form.

Each history ends with an ordinary edit of another file, so the update has something to do either way, and is compared with
a full build of the same tree on every stored column.
"""

from __future__ import annotations

from collections.abc import Callable
from itertools import chain
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.freshness.revisions import graph_dir
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay
from pipeline.fingerprint import create_manifest
from pipeline.heritage import analyze_heritage

STORES = "HOOKS = {}\n\n\ndef on(fn):\n    HOOKS[fn.__name__] = fn\n    return fn\n"
FORGETS = "HOOKS = {}\n\n\ndef on(fn):\n    HOOKS.clear()\n    return fn\n"
USES = "from hooks.registry import on\n\n\n@on\ndef sold():\n    return 1\n"
Step = Callable[[Repo], None]


def _base(repo: Repo) -> None:
    for path, text in {"hooks/__init__.py": "", "hooks/registry.py": STORES, "hooks/events.py": USES, "hooks/other.py": "x = 1\n"}.items():
        repo.write(path, text)


def _link(repo: Repo, name: str, target: str) -> None:
    (repo.path / name).unlink(missing_ok=True)
    (repo.path / name).symlink_to(target)


def _rename_to_text(repo: Repo) -> None:
    repo.git("mv", "hooks/registry.py", "hooks/registry.txt")


def _exclude_vendor(repo: Repo) -> None:
    repo.write(".code-intel.toml", '[exclude]\npatterns = ["vendor/"]\n')


def _rename_into_excluded(repo: Repo) -> None:
    (repo.path / "vendor").mkdir()
    repo.git("mv", "hooks/registry.py", "vendor/registry.py")


def _named(name: str, text: str) -> Step:
    return lambda repo: repo.write(name, text)


def _deleted(name: str) -> Step:
    return lambda repo: (repo.path / name).unlink()


def _file_becomes_a_link(repo: Repo) -> None:
    repo.write("hooks/plain.txt", FORGETS)
    _link(repo, "hooks/registry.py", "plain.txt")


def _registry_is_a_link(repo: Repo) -> None:
    repo.write("hooks/plain.txt", STORES)
    _link(repo, "hooks/registry.py", "plain.txt")


def _link_becomes_a_file(repo: Repo) -> None:
    (repo.path / "hooks/registry.py").unlink()
    repo.write("hooks/registry.py", FORGETS)


def _registry_links_outside(repo: Repo) -> None:
    (repo.path.parent / "outside.py").write_text(STORES)
    _link(repo, "hooks/registry.py", "../../outside.py")


def _edit_outside(repo: Repo) -> None:
    (repo.path.parent / "outside.py").write_text(FORGETS)


def _skipped_edit(repo: Repo) -> None:
    repo.git("update-index", "--skip-worktree", "hooks/registry.py")
    repo.write("hooks/registry.py", FORGETS)


def _normalised_endings(repo: Repo) -> None:
    repo.write(".gitattributes", "*.py text eol=lf\n")


def _other_endings(repo: Repo) -> None:
    (repo.path / "hooks/registry.py").write_bytes(STORES.replace("\n", "\r\n").encode())


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param([_named("hooks/registry.py", FORGETS)], id="an ordinary edit"),
        pytest.param([_rename_to_text], id="renamed to another extension"),
        pytest.param([_exclude_vendor, _rename_into_excluded], id="moved into an excluded folder"),
        pytest.param([_named("hooks/café.py", STORES), _named("hooks/café.py", FORGETS)], id="a name that is not ASCII"),
        pytest.param([_named('hooks/a"b.py', STORES), _named('hooks/a"b.py', FORGETS)], id="a name with a quote"),
        pytest.param([_named("hooks/café.py", STORES), _deleted("hooks/café.py")], id="a deleted name that is not ASCII"),
        pytest.param([_file_becomes_a_link], id="a file becomes a link"),
        pytest.param([_registry_is_a_link, _link_becomes_a_file], id="a link becomes a file"),
        pytest.param([_registry_is_a_link, _named("hooks/plain.txt", FORGETS)], id="the target of a link is edited"),
        pytest.param([_registry_links_outside, _edit_outside], id="a target outside the repository is edited"),
        pytest.param([_skipped_edit], id="a file git is told to skip"),
        pytest.param([_normalised_endings, _other_endings], id="only the line endings change"),
    ],
)
def test_an_update_equals_a_full_build(tmp_path: Path, changes: list[Step]) -> None:
    def last(repo: Repo) -> None:
        changes[-1](repo)
        repo.write("hooks/other.py", "x = 2\n")

    steps = [*((f"before {n}", step) for n, step in enumerate(changes[:-1])), ("change", last)]
    results = run_replay(tmp_path, [*steps, ("next", _named("hooks/other.py", "x = 3\n"))], start=[_base])
    assert results[-2].incremental_path_taken
    for step in results:
        assert step.diff.empty, (step.name, step.diff.summary())
        assert step.db_diff == "", (step.name, step.db_diff)
        assert step.strict == [], (step.name, [str(v) for v in step.strict])


def _launch(repo: Repo) -> None:
    repo.write("pyproject.toml", '[project]\nname = "hooks"\nversion = "1"\n\n[project.scripts]\nsell = "hooks.idle:main"\n')


def _runs_in_docker(repo: Repo) -> None:
    repo.write("Dockerfile", 'FROM python:3.12\nCMD ["python", "-m", "hooks.idle"]\n')


def _intent(repo: Repo) -> None:
    repo.write("hooks/AGENTS.md", "# Hooks\n\n`idle.py` keeps functions called from a notebook.\n")


ALONE = {
    "a file git is told to skip": ([], _skipped_edit),
    "a target outside the repository": ([_registry_links_outside], _edit_outside),
    "a script in pyproject.toml": ([], _launch),
    "a command in a Dockerfile": ([], _runs_in_docker),
    "an AGENTS.md": ([], _intent),
}


@pytest.mark.parametrize("name", ALONE)
def test_an_update_equals_a_full_build_when_nothing_else_changed(tmp_path: Path, name: str) -> None:
    before, change = ALONE[name]
    idle = _named("hooks/idle.py", "def main():\n    return 1\n\n\ndef unused():\n    return 2\n")
    last = run_replay(tmp_path, [("dirty_change", change)], start=[_base, idle, *before])[-1]
    assert last.diff.empty, last.diff.summary()
    assert last.db_diff == "", last.db_diff
    assert last.strict == [], [str(v) for v in last.strict]


def test_switching_a_framework_off_removes_its_routes(tmp_path: Path) -> None:
    def app(repo: Repo) -> None:
        repo.write("app.py", "from flask import Flask\n\napp = Flask(__name__)\n\n\n@app.route('/pay')\ndef pay():\n    return 'ok'\n")
        repo.write("other.py", "x = 1\n")

    off = _named(".code-intel.toml", '[frameworks]\ndisabled = ["flask"]\n')
    before, after = run_replay(tmp_path, [("app", app), ("off", off)])
    assert [sum(n.kind == "Endpoint" for n in step.full.iter_nodes()) for step in (before, after)] == [1, 0]
    assert after.diff.empty, after.diff.summary()
    assert after.strict == [], [str(v) for v in after.strict]


def test_an_edit_committed_while_a_build_runs_is_read_by_the_next_update(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, db = Repo(tmp_path / "repo"), tmp_path / ".code-intel" / "graph.db"
    _base(repo)
    repo.commit("base")

    def edit_first(*args):  # a stage after the parse
        repo.write("hooks/other.py", "def late():\n    return 1\n")
        repo.commit("during the build")
        return analyze_heritage(*args)

    build = ["build", "--repo", str(repo.path), "--db", str(db), "--verbose"]
    with monkeypatch.context() as patch:
        patch.setattr("code_intel.cli.analyze_heritage", edit_first)
        assert CliRunner().invoke(cli, build).exit_code == 0
    output = CliRunner().invoke(cli, [*build, "--incremental"]).output
    assert "Incremental build complete" in output and "falling back" not in output, output
    graph, _ = KnowledgeGraph.deserialize(graph_dir(db) / "graph.pickle")
    assert "late" in {node.name for node in graph.iter_nodes()}


@pytest.mark.parametrize("held", [True, False], ids=["in git", "not in git"])
def test_a_project_file_written_after_a_build_asked_for_it_is_read_by_the_next_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    repo, db = Repo(tmp_path / "repo"), tmp_path / ".code-intel" / "graph.db"
    _base(repo)
    repo.write("hooks/idle.py", "def main():\n    return 1\n")
    repo.commit("base")

    def launch_first(**facts):  # the last step: every stage has looked for the file in vain
        _launch(repo)
        if held:
            repo.commit("during the build")
        return create_manifest(**facts)

    def dead_status(db: Path, *options: str) -> str:
        result = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), *options])
        assert result.exit_code == 0, result.output
        graph, _ = KnowledgeGraph.deserialize(graph_dir(db) / "graph.pickle")
        return next((node.metadata or {})["dead_status"] for node in graph.iter_nodes() if node.id.startswith("hooks/idle.py:main"))

    with monkeypatch.context() as patch:
        patch.setattr("code_intel.cli.create_manifest", launch_first)
        before = dead_status(db)
    assert dead_status(db, "--incremental") == dead_status(tmp_path / "fresh" / "graph.db") != before


WORKSPACE = {"pnpm-workspace.yaml": "packages:\n  - packages/*\n"}  # without it a build reads neither file below
TS = {
    **WORKSPACE,
    "packages/web/package.json": '{"name": "web", "version": "1.0.0"}\n',
    **{
        f"packages/web/{folder}/{name}": text
        for folder in ("old", "new")
        for name, text in {
            "a.ts": f"export function f(): string {{\n  return '{folder}'\n}}\n",
            "use.ts": 'import { f } from "@/a"\n\nexport function g(): string {\n  return f()\n}\n',
        }.items()
    },
}
TSCONFIG = '{{"compilerOptions": {{"baseUrl": ".", "paths": {{"@/*": ["{0}/*"]}}}}}}\n'
PACKAGES = {
    **WORKSPACE,
    "packages/a/package.json": '{"name": "@shop/a", "version": "1.0.0", "main": "index.ts"}\n',
    "packages/a/index.ts": "export function f(): number {\n  return 1\n}\n",
    "packages/b/package.json": '{"name": "@shop/b", "version": "1.0.0", "main": "index.ts"}\n',
    "packages/b/index.ts": 'import { f } from "@shop/a"\n\nexport function g(): number {\n  return f()\n}\n',
}
GO = {
    "go.mod": "module example.com/x\n\ngo 1.22\n",
    "a/a.go": "package a\n\nfunc F() int { return 1 }\n",
    "main.go": 'package main\n\nimport "example.com/x/a"\n\nfunc main() { _ = a.F() }\n',
}
RUST = {
    "Cargo.toml": '[package]\nname = "x"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": "pub fn f() -> i32 {\n    1\n}\n",
    "src/main.rs": "fn main() {\n    let _ = x::f();\n}\n",
}


@pytest.mark.parametrize(
    ("files", "path", "text"),
    [
        pytest.param(
            {**TS, "packages/web/tsconfig.json": TSCONFIG.format("old")},
            "packages/web/tsconfig.json",
            TSCONFIG.format("new"),
            id="tsconfig.json",
        ),
        pytest.param(
            PACKAGES, "packages/a/package.json", PACKAGES["packages/a/package.json"].replace("@shop/a", "@shop/z"), id="package.json"
        ),
        pytest.param(GO, "go.mod", GO["go.mod"].replace("/x", "/y"), id="go.mod"),
        pytest.param(RUST, "Cargo.toml", RUST["Cargo.toml"].replace('"x"', '"y"'), id="Cargo.toml"),
    ],
)
def test_a_changed_project_file_moves_the_links_it_decides(tmp_path: Path, files: dict[str, str], path: str, text: str) -> None:
    def write(repo: Repo) -> None:
        for name, body in files.items():
            repo.write(name, body)

    before, after = run_replay(tmp_path, [("files", write), ("change", _named(path, text))])
    links = [{(e.source_id, e.target_id) for e in step.full.iter_edges() if e.type in ("CALLS", "IMPORTS")} for step in (before, after)]
    assert links[0] != links[1], "the change decides no link, so this proves nothing"
    assert after.diff.empty, after.diff.summary()
    assert after.db_diff == "", after.db_diff
    assert after.strict == [], [str(v) for v in after.strict]


def test_a_frontend_that_is_no_longer_given_leaves_the_graph(tmp_path: Path) -> None:
    repo, frontend = Repo(tmp_path / "repo"), Repo(tmp_path / "web")
    for number in range(9):
        repo.write(f"pad/m{number}.py", f"def f{number}():\n    return {number}\n")
    frontend.write("src/a.ts", "export function far(): number {\n  return 1\n}\n")
    repo.commit("base")
    frontend.commit("base")

    def build(name: str, *options: str) -> list[str]:
        db = tmp_path / name / "graph.db"
        result = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), *options])
        assert result.exit_code == 0, result.output
        graph, _ = KnowledgeGraph.deserialize(graph_dir(db) / "graph.pickle")
        return sorted(map(repr, chain(graph.iter_nodes(), graph.iter_edges())))

    assert any("src/a.ts:far" in row for row in build("kept", "--frontend", str(frontend.path)))
    assert build("kept", "--incremental") == build("fresh")
    assert build("kept", "--incremental") == build("fresh")
