"""What synthesis gathers for a scope, and how an oversized context splits into per-directory chunks.

``gh``, git, the changed-file and symbol lookups, the graph aggregates and the intent store are fakes that answer from
tables and record what they were asked; the "recent" state file is real.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Any

import pytest

from code_intel.synthesis import assembler
from code_intel.synthesis.assembler import AssembledContext, assemble_context, split_context_by_directory


class World:
    """Scripted answers: the PR ``gh`` shows, files changed per ref, commits per git log argument, and the shas a
    "recent" git log lists (or the exception it raises)."""

    def __init__(
        self,
        pr: dict[str, Any] | None = None,
        changed: dict[str, list[str]] | None = None,
        log: dict[str, list[dict[str, str]]] | None = None,
        recent: str | Exception = "",
        intent: list[dict[str, Any]] | Exception | None = None,
    ) -> None:
        self.pr, self.changed, self.log, self.recent, self.intent = pr, changed or {}, log or {}, recent, intent
        self.asked: list[tuple[Any, ...]] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def run(cmd: list[str], **_kwargs: Any) -> Any:
            self.asked.append(("git", *cmd[2:]))
            if isinstance(self.recent, Exception):
                raise self.recent
            return subprocess.CompletedProcess(cmd, 0, stdout=self.recent)

        def symbols(_adapter: Any, files: list[str]) -> list[dict[str, Any]]:
            self.asked.append(("symbols", *files))
            return [{"id": f"{f}::main", "file_path": f} for f in files]

        def git_log(_repo: Path, ref: str, max_commits: int = 100) -> list[dict[str, str]]:
            self.asked.append(("log", ref, max_commits))
            return self.log.get(ref, [])

        patches = {
            "_fetch_pr_details": lambda _repo, number: self.asked.append(("gh", number)) or self.pr,
            "_get_changed_files": lambda _repo, ref: self.asked.append(("changed", ref)) or self.changed.get(ref, []),
            "_map_files_to_nodes": symbols,
            "_git_log_commits": git_log,
            "_gather_blast_radius": lambda _adapter, ids: self.asked.append(("blast", *ids)) or [],
            "_query_processes": lambda _adapter, _ids: ["checkout flow"],
            "_query_communities": lambda _adapter, _ids: ["payments"],
            "_classify_and_fetch_code": lambda _adapter, syms: (syms[:1], [], []),
        }
        for name, fake in patches.items():
            monkeypatch.setattr(assembler, name, fake)
        monkeypatch.setattr(assembler.subprocess, "run", run)

    def search(self, text: str, top_k: int, top_n: int) -> list[dict[str, Any]]:
        self.asked.append(("search", text, top_k, top_n))
        if isinstance(self.intent, Exception):
            raise self.intent
        return self.intent or []


def assemble(monkeypatch: pytest.MonkeyPatch, repo: Path, scope: str, world: World, store: bool = False) -> AssembledContext:
    world.install(monkeypatch)
    return assemble_context(object(), world if store else None, repo, scope)  # pyright: ignore[reportArgumentType]


COMMIT = {"sha": "abc", "subject": "Fix checkout (#12)", "body": ""}


def test_a_pr_scope_gathers_its_files_text_and_commits_and_the_symbols_of_its_python_files(monkeypatch, tmp_path):
    pr = {
        "files": [{"path": "shop/cart.py"}, {"path": "", "filename": "shop/views.py"}, {"path": "README.md"}, "odd", {}],
        "body": "Cart totals were off by one.",
        "comments": [{"body": "LGTM"}, {"body": "  \n"}, {}],
        "reviews": [{"body": "Approved with nits"}],
        "title": "Fix cart totals",
    }
    world = World(pr=pr, log={"--grep=#12": [COMMIT]})
    ctx = assemble(monkeypatch, tmp_path, "12", world)

    assert ctx.scope_description == "PR #12"
    assert ctx.changed_files == ["shop/cart.py", "shop/views.py", "README.md"]
    assert [s["id"] for s in ctx.changed_symbols] == ["shop/cart.py::main", "shop/views.py::main"]
    assert ctx.pr_description == "Cart totals were off by one."
    assert ctx.pr_comments == ["LGTM", "Approved with nits"]
    assert ctx.commit_messages == [COMMIT]
    assert world.asked[:3] == [("gh", 12), ("log", "--grep=#12", 20), ("symbols", "shop/cart.py", "shop/views.py")]


def test_a_pr_no_commit_mentions_stands_in_its_title_and_the_start_of_its_body(monkeypatch, tmp_path):
    ctx = assemble(monkeypatch, tmp_path, "12", World(pr={"title": "Fix cart totals", "body": "b" * 600}))

    assert ctx.commit_messages == [{"sha": "", "subject": "Fix cart totals", "body": "b" * 500}]


def test_a_pr_without_a_title_or_a_commit_has_no_commits(monkeypatch, tmp_path):
    ctx = assemble(monkeypatch, tmp_path, "12", World(pr={"body": "text"}))

    assert ctx.commit_messages == []


def test_a_pr_gh_cannot_show_resolves_to_its_number_alone(monkeypatch, tmp_path):
    world = World(pr=None)
    ctx = assemble(monkeypatch, tmp_path, "12", world)

    assert (ctx.scope_description, ctx.changed_files, ctx.commit_messages, ctx.pr_description) == ("PR #12", [], [], "")
    assert [ask[0] for ask in world.asked] == ["gh", "blast"]


def test_a_commit_range_gathers_its_changed_files_and_up_to_100_commits(monkeypatch, tmp_path):
    world = World(changed={"v1..v2": ["lib/a.py", "lib/b.ts"]}, log={"v1..v2": [COMMIT]})
    ctx = assemble(monkeypatch, tmp_path, "v1..v2", world)

    assert ctx.scope_description == "commits v1..v2"
    assert ctx.changed_files == ["lib/a.py", "lib/b.ts"]
    assert [s["id"] for s in ctx.changed_symbols] == ["lib/a.py::main"]
    assert ("log", "v1..v2", 100) in world.asked


def test_any_other_scope_is_read_as_a_git_ref(monkeypatch, tmp_path):
    world = World(changed={"main": ["lib/a.py"]})
    ctx = assemble(monkeypatch, tmp_path, "main", world)

    assert ctx.scope_description == "ref main"
    assert ctx.changed_files == ["lib/a.py"]


def test_recent_without_a_saved_run_covers_the_last_seven_days_from_the_oldest_commit(monkeypatch, tmp_path):
    world = World(recent="newest\nmiddle\noldest\n", changed={"oldest^..newest": ["lib/a.py"]})
    ctx = assemble(monkeypatch, tmp_path, "recent", world)

    assert world.asked[0] == ("git", "--since=7.days.ago", "--format=%H")
    assert ctx.scope_description == "recent changes"
    assert ctx.changed_files == ["lib/a.py"]
    assert ("log", "oldest^..newest", 100) in world.asked


def test_recent_after_a_saved_run_covers_the_commits_since_it(monkeypatch, tmp_path):
    (tmp_path / ".code-intel").mkdir()
    (tmp_path / ".code-intel" / ".synthesis_state.json").write_text('{"last_run": "2026-01-02T03:04:05"}')
    world = World(recent="only\n")
    assemble(monkeypatch, tmp_path, "recent", world)

    assert world.asked[0] == ("git", "--after=2026-01-02T03:04:05", "--format=%H")
    assert ("changed", "only^..only") in world.asked


@pytest.mark.parametrize("recent", ["\n", subprocess.TimeoutExpired(["git"], 30), OSError("no git")])
def test_recent_with_no_commits_or_no_git_is_empty(monkeypatch, tmp_path, recent):
    ctx = assemble(monkeypatch, tmp_path, "recent", World(recent=recent))

    assert (ctx.scope_description, ctx.changed_files, ctx.changed_symbols, ctx.commit_messages) == (
        "recent changes",
        [],
        [],
        [],
    )


def test_intent_is_searched_by_the_commit_subjects(monkeypatch, tmp_path):
    commits = [{"sha": "a", "subject": "s" * 300, "body": ""}, {"sha": "b", "subject": "t" * 300, "body": ""}]
    world = World(changed={"v1..v2": ["a.py"]}, log={"v1..v2": commits}, intent=[{"text": "why"}])
    ctx = assemble(monkeypatch, tmp_path, "v1..v2", world, store=True)

    assert ("search", ("s" * 300 + " " + "t" * 300)[:500], 20, 10) in world.asked
    assert ctx.intent_results == [{"text": "why"}]


def test_a_failed_intent_search_is_logged_and_the_context_still_assembles(monkeypatch, tmp_path, caplog):
    world = World(changed={"v1..v2": ["a.py"]}, log={"v1..v2": [COMMIT]}, intent=RuntimeError("index down"))
    with caplog.at_level(logging.WARNING, logger=assembler.__name__):
        ctx = assemble(monkeypatch, tmp_path, "v1..v2", world, store=True)

    assert ctx.intent_results == []
    assert [r.getMessage() for r in caplog.records] == ["IntentStore search failed; continuing without intent results"]


def test_only_the_first_20_symbols_are_traced_for_blast_radius(monkeypatch, tmp_path):
    files = [f"m{i:02d}.py" for i in range(25)]
    world = World(changed={"v1..v2": files})
    assemble(monkeypatch, tmp_path, "v1..v2", world)

    (blast,) = [ask for ask in world.asked if ask[0] == "blast"]
    assert blast[1:] == tuple(f"m{i:02d}.py::main" for i in range(20))


def context(symbols: list[dict[str, Any]], files: list[str], code: list[dict[str, Any]]) -> AssembledContext:
    return AssembledContext(
        scope_description="PR #9",
        changed_files=files,
        changed_symbols=symbols,
        blast_radius=[{"id": "far"}],
        processes=["checkout flow"],
        communities=["payments"],
        commit_messages=[COMMIT],
        pr_description="body",
        pr_comments=["LGTM"],
        intent_results=[{"text": "why"}],
        entry_points=code,
        key_functions=[],
        helper_metadata=[],
    )


def symbols_in(directory: str, count: int) -> list[dict[str, Any]]:
    return [{"id": f"{directory}:{i}", "file_path": f"{directory}/f{i}.py"} for i in range(count)]


def test_a_context_splits_by_directory_and_small_directories_pool_into_misc(monkeypatch):
    symbols = symbols_in("shop/cart", 5) + symbols_in("shop/views", 2) + symbols_in("lib", 1)
    files = ["shop/cart/f0.py", "shop/views/f0.py", "docs/guide.md"]
    code = [symbols[0], symbols[6], {"id": "elsewhere"}]
    ctx = context(symbols, files, code)
    chunks = split_context_by_directory(ctx)

    assert [c.scope_description for c in chunks] == ["PR #9 [(misc)]", "PR #9 [shop/cart]"]
    misc, cart = chunks
    assert [s["id"] for s in cart.changed_symbols] == [f"shop/cart:{i}" for i in range(5)]
    assert [s["id"] for s in misc.changed_symbols] == ["shop/views:0", "shop/views:1", "lib:0"]
    assert cart.changed_files == ["shop/cart/f0.py"]
    assert misc.changed_files == ["shop/views/f0.py", "docs/guide.md"]
    assert (cart.entry_points, misc.entry_points) == ([symbols[0]], [symbols[6]])


def test_every_chunk_shares_the_whole_contexts_graph_aggregates_and_intent(monkeypatch):
    ctx = context(symbols_in("a/b", 5) + symbols_in("c/d", 5), [], [])

    for chunk in split_context_by_directory(ctx):
        for name in ("blast_radius", "processes", "communities", "commit_messages", "pr_comments", "intent_results"):
            assert getattr(chunk, name) is getattr(ctx, name)
        assert chunk.pr_description == "body"


def test_a_directory_over_500_symbols_splits_one_level_deeper(monkeypatch, caplog):
    ctx = context(symbols_in("big/pkg/one", 300) + symbols_in("big/pkg/two", 250), [], [])
    with caplog.at_level(logging.INFO, logger=assembler.__name__):
        chunks = split_context_by_directory(ctx)

    assert [c.scope_description for c in chunks] == ["PR #9 [big/pkg] [big/pkg/one]", "PR #9 [big/pkg] [big/pkg/two]"]
    assert [r.getMessage() for r in caplog.records] == ["Chunk [big/pkg] has 550 symbols, splitting deeper (depth 3)"]
