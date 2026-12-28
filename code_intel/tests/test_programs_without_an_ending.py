"""A command such as ``bin/ship``, of which only the first line says what it is written in, belongs to the graph."""

import json
import os
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.commands import cli as commands
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.freshness.revisions import resolve_graph
from code_intel.review.snapshot import SnapshotBuilder
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from code_intel.tests.graph_fixture import _GIT_ENV, build_graph, call_pairs, write_repo
from code_intel.tests.test_explain import ask
from code_intel.tests.test_review_refresh import _clean, _shape
from pipeline.invariants import strict_violations
from pipeline.languages.of_file import is_python, program

SHIP = """#!/usr/bin/env python3
from lib import cost


def deliver(order):
    return order + cost()


def main():
    deliver(1)


if __name__ == "__main__":
    main()
"""


@pytest.mark.parametrize(
    ("line", "runs"),
    [
        ("#!/usr/bin/env python3", "python"),
        ("#!/usr/bin/python3.12 -u", "python"),
        ("#! /usr/local/bin/pypy3", "pypy"),
        ("#!/usr/bin/env -S uv run --script", "python"),
        ("#!/usr/bin/env -S PYTHONPATH=lib python3 -u", "python"),
        ("#!/usr/bin/env -Spython3 -u", "python"),
        ("#!/usr/bin/env -S -u HOME -C /tmp python3.13t", "python"),
        ("#!/usr/bin/env --split-string=python3 -u", "python"),
        ('#!/usr/bin/env -S NAME="a b" python3', "python"),
        ("#!/usr/bin/env -S uv run --with rich python3", "python"),
        ("#!/usr/bin/env -S uv run --python 3.12 python -W ignore", "python"),
        ("#!/usr/bin/env -S uv run python -m asyncio", "python"),
        ("#!/usr/bin/env -S uv --project . run --quiet --script", "python"),
        ("#!/usr/bin/env -S uv run -q -s", "python"),
        ("#!/usr/bin/python3.6m", "python"),
        ("#!/usr/libexec/platform-python", "platform-python"),
        ("#!/usr/bin/env -S uv run bash", None),
        ("#!/usr/bin/env -S uv run bash -s", None),
        ("#!/usr/bin/env -S uv tool run ruff", None),
        ("#!/usr/bin/env node", "node"),
        ("#!/usr/bin/nodejs --harmony", "nodejs"),
        ("#!/usr/bin/env node18", "node"),
        ("#!/usr/bin/env -S node --no-warnings", "node"),
        ("#!/usr/bin/env -S NODE_ENV=production node", "node"),
        ("#!/usr/bin/env -S deno run --allow-read", "deno"),
        ("#!/usr/bin/env -S bun run", "bun"),
        ("#!/usr/bin/env bun", "bun"),
        ("#!/usr/bin/env ts-node-esm", "ts-node-esm"),
        ("#!/usr/bin/env -S npx tsx", "tsx"),
        ("#!/usr/bin/env -S npx --yes tsx@4.19 --no-cache", "tsx"),
        ("#!/usr/bin/env -S npx -y -p typescript --package=@types/node -p ts-node ts-node --files", "ts-node"),
        ("#!/usr/bin/env -S npm exec -- tsx", "tsx"),
        ("#!/usr/bin/env -S npm --silent x tsx", "tsx"),
        ("#!/usr/bin/env -S pnpm exec tsx", "tsx"),
        ("#!/usr/bin/env -S pnpm --silent dlx --package zx zx", "zx"),
        ("#!/usr/bin/env -S pnpm tsx", "tsx"),
        ("#!/usr/bin/env pnpx tsx", "tsx"),
        ("#!/usr/bin/env -S yarn node", "node"),
        ("#!/usr/bin/env -S yarn dlx -q -p zx zx", "zx"),
        ("#!/usr/bin/env -S yarn run -T tsx", "tsx"),
        ("#!/usr/bin/env -S bunx --bun tsx", "tsx"),
        ("#!/usr/bin/env -S bun x tsx", "tsx"),
        ("#!/usr/bin/env -S npx bun run", "bun"),
        ("#!/usr/bin/env -S node --import tsx", "tsx"),
        ("#!/usr/bin/env -S yarn node --loader=ts-node/esm --no-warnings", "ts-node"),
        ("#!/usr/bin/env -S node -r dotenv/config -r ts-node/register", "ts-node"),
        ("#!/usr/bin/env -S node -r dotenv/config", "node"),
        ("#!/usr/bin/env -S npx -c 'tsx x'", None),
        ("#!/usr/bin/env -S npx --package tsx", None),
        ("#!/usr/bin/env -S npm run build", None),
        ("#!/usr/bin/env npx", None),
        ("#!/bin/sh", "sh"),
        ("#!/usr/bin/env uv", None),
        ("#!/usr/bin/env", None),
        ("#!", None),
        ("# python3", None),
        ("", None),
    ],
)
def test_the_program_that_a_first_line_names(line: str, runs: str | None) -> None:
    assert program(f"{line}\nprint()\n".encode()) == runs


def test_a_program_without_an_ending_is_read_as_its_first_line_says(tmp_path: Path) -> None:
    others = {"README": "# not a program\n", "LICENSE": "MIT\n", "bin/stop": "#!/bin/sh\necho deliver\n", "bin/data": "\0\1\2"}
    graph = build_graph(tmp_path, {"bin/ship": SHIP, "app.py": "def main():\n    pass\n", **others})
    assert ("bin/ship:main:Function", "bin/ship:deliver:Function") in call_pairs(graph)
    assert {n.file_path for n in graph.iter_nodes() if n.kind == NodeKind.FILE} == {"bin/ship", "app.py"}


STOP = "#!/usr/bin/env python3\nfrom lib import cost\n\n\ndef stop():\n    return cost()\n\n\nstop()\n"


def _asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]) -> Repo:
    """A project whose graph was built, and from which two questions were answered: the second one compared nothing any more."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    repo = Repo(tmp_path / "repo")
    parts = {f"lib/part{n}.py": f"def part{n}():\n    return {n}\n" for n in range(9)}
    for path, text in {".gitignore": ".code-intel/\n", "bin/lib.py": "def cost():\n    return 1\n", **parts, **files}.items():
        repo.write(path, text)
        os.utime(repo.path / path, (1e9, 1e9))
    repo.commit("one")
    monkeypatch.chdir(repo.path)
    build(repo.path, repo.path / ".code-intel/graph.db", incremental=False)
    assert [_callers("cost") for _ in range(2)] == [_callers("cost")] * 2
    return repo


def _callers(name: str) -> set[str]:
    asked = CliRunner().invoke(commands, ["callers", name, "--json"], catch_exceptions=False)
    assert asked.exit_code == 0, asked.output
    return {row["name"] for row in json.loads(asked.stdout)["callers"]}


@pytest.mark.parametrize("before", ["#!/bin/sh\necho stop\n", "", STOP.split("\n", 1)[1]], ids=["a shell script", "empty", "no first line"])
def test_a_question_sees_a_file_that_becomes_a_program_where_it_lies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: str) -> None:
    repo = _asked(tmp_path, monkeypatch, {"bin/stop": before, "LICENSE": "MIT\n"})
    assert _callers("cost") == set()
    (repo.path / "bin/stop").write_text(STOP)  # its folder stays as it is
    assert _callers("cost") == {"stop"}
    (repo.path / "bin/stop").write_text(before)
    assert _callers("cost") == set()


def test_a_question_waits_for_a_program_also_beside_a_language_that_it_does_not_wait_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    go = {"go.mod": "module example.com/shop\n\ngo 1.22\n", "main.go": "package main\n\nfunc main() {}\n"}
    repo = _asked(tmp_path, monkeypatch, {"bin/stop": STOP, **go})
    repo.write("bin/stop", STOP.replace("def stop", "def halt").replace("\nstop()", "\nhalt()"))
    assert _callers("cost") == {"halt"}


def test_the_tools_say_of_a_program_what_they_say_of_a_file_with_an_ending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Of one with a syntax error, of what an edit changed, and why a line is there."""
    from code_intel.advanced.why import code_notes
    from code_intel.mcp.code import Source
    from code_intel.mcp.tools.context import format_context
    from code_intel.mcp.tools.detect_changes import format_detect_changes

    said = []
    for path in ("bin/ship", "bin/ship.py"):
        monkeypatch.undo()
        repo = _asked(tmp_path / path.replace("/", "-"), monkeypatch, {path: SHIP})
        repo.write(path, SHIP.replace("    deliver(1)\n", "    # because\n    deliver(1\n"))
        graph = resolve_graph(repo.path / ".code-intel/graph.db")
        with GraphStore(graph) as store:
            store.init_db(read_only=True)
            source = Source({"": repo.path}, graph.parent)
            context = format_context(f"{path}:main:Function", store, "", include_hints=False, include=["code"], source=source)
            changes = [format_detect_changes(store, str(repo.path), None, "", scope=scope) for scope in (None, "be")]
        lines = (repo.path / path).read_text().splitlines()
        notes = code_notes(lines, path, 1, len(lines))
        said.append([str(part).replace(path, "PROGRAM") for part in (context, *changes, notes)])
    assert said[0] == said[1]
    assert "cannot read line" in said[0][0] and "deliver" in said[0][1] and "because" in said[0][3]


def test_a_search_and_the_pages_have_a_program_as_they_have_a_file_with_an_ending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from code_intel.skills.sites import find_sites
    from code_intel.synthesis.module_docs import DocsOptions, generate_docs

    said = []
    for path in ("bin/ship", "bin/ship.py"):
        monkeypatch.undo()
        root = tmp_path / path.replace("/", "-")
        repo = _asked(root, monkeypatch, {path: SHIP, "Makefile": "deliver:\n\ttrue\n"})
        graph = resolve_graph(repo.path / ".code-intel/graph.db")
        with GraphStore(graph) as store:
            store.init_db(read_only=True)
            sites = find_sites(store, f"{path}:deliver:Function", repo.path)
        generate_docs(load(graph), repo.path, root / "docs", DocsOptions(git=False))
        page = (root / "docs/modules/bin.md").read_text()
        said.append(
            [json.dumps(sites.as_dict(), sort_keys=True).replace(path, "PROGRAM"), page.replace(path, "PROGRAM").replace("ship.py", "ship")]
        )
    assert said[0] == said[1]
    assert "main" in said[0][0] and "deliver" in said[0][1]


def test_a_link_to_a_program_is_no_second_program(tmp_path: Path) -> None:
    repo = write_repo(tmp_path / "repo", {"src/ship.py": SHIP, "src/lib.py": "def cost():\n    return 1\n"})
    (repo / "bin").mkdir()
    (repo / "bin/ship").symlink_to("../src/ship.py")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=_GIT_ENV)
    db = tmp_path / "out" / "graph.db"
    build(repo, db, incremental=False)
    assert {n.file_path for n in load(db).iter_nodes() if n.kind == NodeKind.FILE} == {"src/ship.py", "src/lib.py"}


def test_an_update_goes_by_what_the_first_line_says_now(tmp_path: Path) -> None:
    others = {f"lib/part{n}.py": f"def part{n}():\n    return {n}\n" for n in range(9)}
    repo, db = (
        write_repo(tmp_path / "repo", {"bin/ship": SHIP, "bin/lib.py": "def cost():\n    return 1\n", **others}),
        tmp_path / "out" / "graph.db",
    )
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "one"], cwd=repo, check=True, env=_GIT_ENV
    )
    build(repo, db, incremental=False)
    texts = {
        "one call more": SHIP.replace("return order", "return pack(order)") + "\n\ndef pack(order):\n    return order\n",
        "a shell script": SHIP.replace("env python3", "env sh"),
        "and back": SHIP,
        "no first line": SHIP.split("\n", 1)[1],
    }
    for text in texts.values():
        (repo / "bin/ship").write_text(text)
        assert "Incremental build complete" in build(repo, db, incremental=True)
        full = tmp_path / "full" / "graph.db"
        build(repo, full, incremental=False)
        updated = load(db)
        assert strict_violations(updated, load(full)) == []
        assert stored_db_diff(db, full) == ""
        assert ("bin/ship" in {n.file_path for n in updated.iter_nodes()}) == text.startswith("#!/usr/bin/env python3")


@pytest.mark.parametrize(("base", "head"), [("python3", "python3"), ("python3", "sh"), ("sh", "python3")])
def test_a_review_goes_by_the_first_line_of_each_side(git_repo, base: str, head: str) -> None:
    repo = git_repo()
    repo.write("bin/lib.py", "def cost():\n    return 1\n")
    repo.write("bin/ship", SHIP.replace("python3", base))
    before = repo.commit("before")
    repo.write("bin/ship", SHIP.replace("python3", head).replace("deliver(1)", "deliver(2)\n    deliver(3)"))
    after = repo.commit("after")
    events: list[str] = []
    with SnapshotBuilder(repo.path, log=events.append) as builder:
        sides = builder.pair(before, after)[:2]
    assert f"Review graph refreshed from {before[:12]} to {after[:12]}" in events
    for side, commit, runs in zip(sides, (before, after), (base, head), strict=True):
        assert _shape(side.graph) == _clean(repo, commit)
        assert ("bin/ship" in {n.file_path for n in side.graph.iter_nodes()}) == (runs == "python3")


def _reviewed(git_repo, path: str) -> list[str]:
    """What a review says of a parameter more and a function less in a program with callers, tests aside; its own path left out."""
    from code_intel.review.engine import review  # the whole engine: only this test needs it

    repo = git_repo(path.replace("/", "-"))
    more = "\n\ndef pack(order):\n    return order\n\n\ndef send(order):\n    return pack(order) + deliver(order)\n"
    more += "\n\ndef boxed(order):\n    return pack(order)\n"
    repo.write("bin/lib.py", "def cost():\n    return 1\n")
    repo.write(path, SHIP + more)
    before = repo.commit("before")
    now = (SHIP + more).replace("def deliver(order):", "def deliver(order, where):").replace("def pack(order):\n    return order\n", "")
    # where the call stood, a variable has the name now: that is no use of the function
    repo.write(path, now.replace("    return pack(order)\n", "    pack = 1\n    return pack\n"))
    after = repo.commit("after")
    report = review(repo.path, base=before, head=after)
    said = [(f.rule, f.severity, f.title, f.line, sorted((e.path, e.line) for e in f.evidence)) for f in report.findings]
    changed = [(c.name, c.change) for c in report.changed]
    return [str(part).replace(path, "PROGRAM") for part in (*sorted(said, key=str), *sorted(changed))]


def test_a_review_finds_who_still_names_what_a_program_lost(git_repo) -> None:
    from code_intel.review.engine import review

    said = []
    for path in ("bin/ship", "bin/ship.py"):
        repo = git_repo(path.replace("/", "+"))
        repo.write("bin/lib.py", "def cost():\n    return 1\n")
        repo.write(path, SHIP.replace("    deliver(1)\n", "    deliver(1)\n    print(deliver)\n"))
        before = repo.commit("before")
        repo.write(
            path, SHIP.replace("def deliver(order):\n    return order + cost()\n\n\n", "").replace("(1)\n", "(1)\n    print(deliver)\n")
        )
        after = repo.commit("after")
        found = review(repo.path, base=before, head=after).findings
        said.append(
            sorted(
                str((f.rule, f.severity, f.title, f.line, [(e.path, e.line) for e in f.evidence])).replace(path, "PROGRAM") for f in found
            )
        )
    assert said[0] == said[1] and said[0]


def test_a_review_says_of_a_program_what_it_says_of_a_file_with_an_ending(git_repo) -> None:
    said = _reviewed(git_repo, "bin/ship")
    assert any("PROGRAM" in part for part in said)
    assert said == _reviewed(git_repo, "bin/ship.py")


def test_dead_code_says_of_a_program_what_it_says_of_a_file_with_an_ending(tmp_path: Path) -> None:
    more = "\n\ndef for_a_test():\n    return 1\n\n\ndef nobody():\n    return 2\n"
    test = (
        "import runpy\nfrom pathlib import Path\n\n\ndef test_it():\n"
        '    runpy.run_path(str(Path(__file__).parent.parent / "PROGRAM"))["for_a_test"]()\n'
    )
    said = []
    for path in ("bin/ship", "bin/ship.py"):
        files = {path: SHIP + more, "bin/lib.py": "def cost():\n    return 1\n", "tests/test_ship.py": test.replace("PROGRAM", path)}
        graph = build_graph(tmp_path / path.replace("/", "-"), files)
        said.append(
            {
                n.name: (n.metadata or {}).get("dead_status")
                for n in graph.iter_nodes()
                if n.file_path == path and n.kind == NodeKind.FUNCTION
            }
        )
    assert said[0] == said[1]
    assert said[0]["nobody"] != "alive"
    assert {name for name, status in said[0].items() if status == "alive"} >= {"main", "deliver"}


def test_a_review_shows_the_lines_of_a_program_that_use_what_changed(git_repo) -> None:
    from code_intel.review.linemap import git_diff
    from code_intel.review.outside import lines_that_name

    repo = git_repo()
    repo.write("bin/lib.py", "def cost():\n    return 1\n")
    repo.write("bin/ship", SHIP.replace("def main", "# cost() is one\ndef main"))
    repo.write("bin/stop", "#!/bin/sh\ncost\n")
    before = repo.commit("before")
    repo.write("bin/lib.py", "def cost():\n    return 2\n")
    after = repo.commit("after")
    outside = lines_that_name(repo.path, git_diff(repo.path, before, after), 10_000)
    assert outside.rows == [f"- bin/ship:{SHIP[: SHIP.index('return order + cost()')].count(chr(10)) + 1}: return order + cost()"]


def test_a_command_of_a_library_in_a_program_is_alive(tmp_path: Path) -> None:
    text = "#!/usr/bin/env python3\nimport click\n\n\n@click.group()\ndef cli():\n    pass\n\n\n@cli.command()\ndef send():\n    pass\n"
    said = []
    for path in ("bin/ship", "bin/ship.py"):
        graph = build_graph(tmp_path / path.replace("/", "-"), {path: text})
        said.append(
            {
                n.name: ((n.metadata or {}).get("dead_status"), (n.metadata or {}).get("alive_reason"))
                for n in graph.iter_nodes()
                if n.kind == NodeKind.FUNCTION
            }
        )
    assert said[0] == said[1] and said[0]["send"][0] == "alive"


HELD = """#!/usr/bin/env python3
import threading

from django.db import models


class Order(models.Model):
    total: int = 0

    def nobody(self):
        return self.total


class Worker(threading.Thread):
    def __init__(self, order: Order):
        super().__init__()
        self.order = order

    def run(self):
        self.order.total = 2


Worker(Order()).start()
"""


def test_the_classes_of_a_program_are_read_as_those_of_a_file_with_an_ending(tmp_path: Path) -> None:
    said = []
    for path in ("bin/ship", "bin/ship.py"):
        graph = build_graph(
            tmp_path / path.replace("/", "-"), {path: HELD, "pyproject.toml": '[project]\nname = "x"\ndependencies = ["django"]\n'}
        )
        uses = {
            (*(part.replace("ship.py", "ship") for part in (edge.source_id, str(edge.type), edge.target_id)), edge.confidence)
            for kind in (EdgeType.READS, EdgeType.WRITES)
            for edge in graph.get_edges(edge_type=kind)
        }
        methods = {
            n.name: ((n.metadata or {}).get("dead_status"), reason.replace("ship.py", "ship") if reason is not None else None)
            for n in graph.iter_nodes()
            if n.kind == NodeKind.METHOD
            for reason in [(n.metadata or {}).get("alive_reason")]
        }
        said.append((uses, methods))
        assert all(is_python(n) for n in graph.iter_nodes() if n.kind == NodeKind.FIELD)
    assert said[0] == said[1]
    uses, methods = said[0]
    assert {(kind, target) for _, kind, target, _ in uses} >= {(kind, "bin/ship:Order.total:Field") for kind in ("READS", "WRITES")}
    assert methods["run"][0] == "alive" and methods["nobody"][0] != "alive"


def test_how_a_program_works_is_told_with_its_code(tmp_path: Path) -> None:
    said = []
    for path in ("bin/ship", "bin/ship.py"):
        folder = tmp_path / path.replace("/", "-")
        build_graph(folder, {path: SHIP, "bin/lib.py": "def cost():\n    return 1\n"})
        said.append(ask(folder, "deliver").replace("ship.py", "ship"))
    assert said[0] == said[1] and "return order + cost()" in said[0]
