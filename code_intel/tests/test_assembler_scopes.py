"""What synthesis gathers for a scope, and how an oversized context splits into per-directory chunks.

``gh``, git, the changed-file and symbol lookups, the graph aggregates and the intent store are fakes that answer from
tables and record what they were asked; the "recent" state file is real.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from code_intel.synthesis import assembler
from code_intel.synthesis.assembler import AssembledContext, assemble_context, split_context_by_directory

COMMIT = {"sha": "abc", "subject": "Fix checkout (#12)", "body": ""}


class World:
    """Scripted answers: the PR ``gh`` shows, files changed per ref, commits per git log argument, and what the
    "recent" git log prints (or raises)."""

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

    def kinds(self) -> list[str]:
        return [ask[0] for ask in self.asked]

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def run(cmd: list[str], cwd: Path, **_kwargs: Any) -> Any:
            self.asked.append(("run", *cmd, cwd))
            if isinstance(self.recent, Exception):
                raise self.recent
            return subprocess.CompletedProcess(cmd, 0, stdout=self.recent)

        def fetch_pr(_repo: Path, number: int) -> dict[str, Any] | None:
            self.asked.append(("gh", number))
            return self.pr

        def changed_files(_repo: str, ref: str) -> list[str]:
            self.asked.append(("changed", ref))
            return self.changed.get(ref, [])

        def symbols(_adapter: Any, files: list[str]) -> list[dict[str, Any]]:
            self.asked.append(("symbols", *files))
            return [{"id": f"{f}::main", "file_path": f} for f in files]

        def git_log(_repo: Path, ref: str, max_commits: int = 100) -> list[dict[str, str]]:
            self.asked.append(("log", ref, max_commits))
            return self.log.get(ref, [])

        def graph(kind: str, answer: list[Any]) -> Any:
            def ask(_adapter: Any, ids: list[str]) -> list[Any]:
                self.asked.append((kind, *ids))
                return answer

            return ask

        monkeypatch.setattr(assembler, "fetch_pr_details", fetch_pr)
        monkeypatch.setattr(assembler, "_get_changed_files", changed_files)
        monkeypatch.setattr(assembler, "_map_files_to_nodes", symbols)
        monkeypatch.setattr(assembler, "_git_log_commits", git_log)
        monkeypatch.setattr(assembler, "_gather_blast_radius", graph("blast", []))
        monkeypatch.setattr(assembler, "_query_processes", graph("processes", ["checkout flow"]))
        monkeypatch.setattr(assembler, "_query_communities", graph("communities", ["payments"]))
        monkeypatch.setattr(assembler, "_classify_and_fetch_code", lambda _adapter, syms: (syms[:1], [], []))
        monkeypatch.setattr(assembler, "subprocess", SimpleNamespace(run=run, SubprocessError=subprocess.SubprocessError))

    def search(self, text: str, top_k: int, top_n: int) -> list[dict[str, Any]]:
        self.asked.append(("search", text, top_k, top_n))
        if isinstance(self.intent, Exception):
            raise self.intent
        return self.intent or []


def assemble(monkeypatch: pytest.MonkeyPatch, repo: Path, scope: str, world: World, store: bool = False) -> AssembledContext:
    world.install(monkeypatch)
    return assemble_context(object(), world if store else None, repo, scope)  # pyright: ignore[reportArgumentType]


def test_a_pr_scope_takes_each_files_path_or_else_its_filename(monkeypatch, tmp_path):
    files = [{"path": "shop/cart.py", "filename": "old.py"}, {"path": "", "filename": "shop/views.py"}, "odd", {}]
    ctx = assemble(monkeypatch, tmp_path, "12", World(pr={"files": files}))

    assert ctx.scope_description == "PR #12"
    assert ctx.changed_files == ["shop/cart.py", "shop/views.py"]


def test_only_a_scopes_python_files_are_looked_up_as_symbols(monkeypatch, tmp_path):
    world = World(pr={"files": [{"path": "shop/cart.py"}, {"path": "README.md"}, {"path": "web/app.ts"}]})
    ctx = assemble(monkeypatch, tmp_path, "12", world)

    assert ("symbols", "shop/cart.py") in world.asked
    assert [s["id"] for s in ctx.changed_symbols] == ["shop/cart.py::main"]


def test_a_pr_scope_carries_its_body_and_the_comments_and_reviews_that_hold_text(monkeypatch, tmp_path):
    pr = {
        "body": "Cart totals were off by one.",
        "comments": [{"body": "LGTM"}, {"body": "  \n"}, {}, {"body": 42}],
        "reviews": [{"body": "Approved with nits"}],
    }
    ctx = assemble(monkeypatch, tmp_path, "12", World(pr=pr))

    assert ctx.pr_description == "Cart totals were off by one."
    assert ctx.pr_comments == ["LGTM", "42", "Approved with nits"]


def test_a_pr_with_a_null_body_has_an_empty_description(monkeypatch, tmp_path):
    ctx = assemble(monkeypatch, tmp_path, "12", World(pr={"body": None, "title": "Fix cart"}))

    assert ctx.pr_description == ""
    assert ctx.commit_messages == [{"sha": "", "subject": "Fix cart", "body": ""}]


def test_a_pr_scope_takes_up_to_20_commits_that_mention_its_number(monkeypatch, tmp_path):
    world = World(pr={"title": "Fix cart"}, log={"--grep=#12": [COMMIT]})
    ctx = assemble(monkeypatch, tmp_path, "12", world)

    assert ("log", "--grep=#12", 20) in world.asked
    assert ctx.commit_messages == [COMMIT]


def test_a_pr_no_commit_mentions_gets_a_commit_made_of_its_title_and_the_start_of_its_body(monkeypatch, tmp_path):
    ctx = assemble(monkeypatch, tmp_path, "12", World(pr={"title": "Fix cart totals", "body": "b" * 600}))

    assert ctx.commit_messages == [{"sha": "", "subject": "Fix cart totals", "body": "b" * 500}]


def test_a_pr_without_a_title_or_a_commit_has_no_commits(monkeypatch, tmp_path):
    ctx = assemble(monkeypatch, tmp_path, "12", World(pr={"body": "text"}))

    assert ctx.commit_messages == []


def test_a_pr_gh_cannot_show_resolves_to_its_label_alone(monkeypatch, tmp_path):
    world = World(pr=None)
    ctx = assemble(monkeypatch, tmp_path, "12", world)

    assert (ctx.scope_description, ctx.changed_files, ctx.commit_messages, ctx.pr_description) == ("PR #12", [], [], "")
    assert "log" not in world.kinds() and "symbols" not in world.kinds()


def test_a_commit_range_gathers_its_changed_files_and_up_to_100_commits(monkeypatch, tmp_path):
    world = World(changed={"v1..v2": ["lib/a.py"]}, log={"v1..v2": [COMMIT]})
    ctx = assemble(monkeypatch, tmp_path, "v1..v2", world)

    assert ctx.scope_description == "commits v1..v2"
    assert ctx.changed_files == ["lib/a.py"]
    assert ("log", "v1..v2", 100) in world.asked
    assert ctx.commit_messages == [COMMIT]


def test_any_other_scope_is_read_as_a_git_ref(monkeypatch, tmp_path):
    world = World(changed={"main": ["lib/a.py"]})
    ctx = assemble(monkeypatch, tmp_path, "main", world)

    assert ctx.scope_description == "ref main"
    assert ("changed", "main") in world.asked


def test_recent_without_a_saved_run_asks_git_for_the_last_seven_days_in_the_repo(monkeypatch, tmp_path):
    world = World(recent="newest\nmiddle\noldest\n")
    ctx = assemble(monkeypatch, tmp_path, "recent", world)

    assert world.asked[0] == ("run", "git", "log", "--since=7.days.ago", "--format=%H", tmp_path)
    assert ctx.scope_description == "recent changes"


def test_recent_covers_the_range_from_before_the_oldest_commit_to_the_newest(monkeypatch, tmp_path):
    world = World(recent="newest\nmiddle\noldest\n", changed={"oldest^..newest": ["lib/a.py"]})
    ctx = assemble(monkeypatch, tmp_path, "recent", world)

    assert ctx.changed_files == ["lib/a.py"]
    assert ("log", "oldest^..newest", 100) in world.asked


def test_recent_after_a_saved_run_asks_for_the_commits_since_it(monkeypatch, tmp_path):
    (tmp_path / ".code-intel").mkdir()
    (tmp_path / ".code-intel" / ".synthesis_state.json").write_text('{"last_run": "2026-01-02T03:04:05"}')
    world = World(recent="only\n")
    assemble(monkeypatch, tmp_path, "recent", world)

    assert world.asked[0] == ("run", "git", "log", "--after=2026-01-02T03:04:05", "--format=%H", tmp_path)


@pytest.mark.parametrize("recent", ["\n", subprocess.TimeoutExpired(["git"], 30), OSError("no git")])
def test_recent_with_no_commits_or_no_git_is_empty(monkeypatch, tmp_path, recent):
    ctx = assemble(monkeypatch, tmp_path, "recent", World(recent=recent))

    assert (ctx.scope_description, ctx.changed_files, ctx.changed_symbols, ctx.commit_messages) == (
        "recent changes",
        [],
        [],
        [],
    )


def test_intent_is_searched_by_the_commit_subjects_up_to_500_characters(monkeypatch, tmp_path):
    commits = [{"sha": "a", "subject": "s" * 300, "body": ""}, {"sha": "b", "subject": "t" * 300, "body": ""}]
    world = World(log={"v1..v2": commits}, intent=[{"text": "why"}])
    ctx = assemble(monkeypatch, tmp_path, "v1..v2", world, store=True)

    assert ("search", ("s" * 300 + " " + "t" * 300)[:500], 20, 10) in world.asked
    assert ctx.intent_results == [{"text": "why"}]


def test_a_scope_without_commits_is_not_searched_for_intent(monkeypatch, tmp_path):
    world = World(changed={"v1..v2": ["a.py"]})
    assemble(monkeypatch, tmp_path, "v1..v2", world, store=True)

    assert "search" not in world.kinds()


def test_a_failed_intent_search_is_logged_and_the_context_still_assembles(monkeypatch, tmp_path, caplog):
    world = World(log={"v1..v2": [COMMIT]}, intent=RuntimeError("index down"))
    with caplog.at_level(logging.WARNING, logger=assembler.__name__):
        ctx = assemble(monkeypatch, tmp_path, "v1..v2", world, store=True)

    assert ctx.intent_results == []
    assert [r.getMessage() for r in caplog.records] == ["IntentStore search failed; continuing without intent results"]


def test_only_the_first_20_symbols_are_traced_for_blast_radius(monkeypatch, tmp_path):
    world = World(changed={"v1..v2": [f"m{i:02d}.py" for i in range(25)]})
    assemble(monkeypatch, tmp_path, "v1..v2", world)

    (blast,) = [ask for ask in world.asked if ask[0] == "blast"]
    assert blast[1:] == tuple(f"m{i:02d}.py::main" for i in range(20))


def test_processes_and_communities_are_asked_about_every_symbol(monkeypatch, tmp_path):
    ids = tuple(f"m{i:02d}.py::main" for i in range(25))
    world = World(changed={"v1..v2": [f"m{i:02d}.py" for i in range(25)]})
    ctx = assemble(monkeypatch, tmp_path, "v1..v2", world)

    assert ("processes", *ids) in world.asked and ("communities", *ids) in world.asked
    assert (ctx.processes, ctx.communities) == (["checkout flow"], ["payments"])


def context(symbols: list[dict[str, Any]], files: list[str] | None = None, code: list[dict[str, Any]] | None = None) -> AssembledContext:
    code = code or []
    return AssembledContext(
        scope_description="PR #9",
        changed_files=files or [],
        changed_symbols=symbols,
        blast_radius=[{"id": "far"}],
        processes=["checkout flow"],
        communities=["payments"],
        commit_messages=[COMMIT],
        pr_description="body",
        pr_comments=["LGTM"],
        intent_results=[{"text": "why"}],
        entry_points=code,
        key_functions=code,
        helper_metadata=code,
    )


def symbols_in(directory: str, count: int) -> list[dict[str, Any]]:
    prefix = f"{directory}/" if directory else ""
    return [{"id": f"{directory}:{i}", "file_path": f"{prefix}f{i}.py"} for i in range(count)]


def labels(chunks: list[AssembledContext]) -> list[str]:
    return [chunk.scope_description for chunk in chunks]


def test_a_context_splits_into_one_chunk_per_two_level_directory_in_name_order():
    chunks = split_context_by_directory(context(symbols_in("web/ui/forms", 5) + symbols_in("shop/cart", 5)))

    assert labels(chunks) == ["PR #9 [shop/cart]", "PR #9 [web/ui]"]
    assert [s["id"] for s in chunks[0].changed_symbols] == [f"shop/cart:{i}" for i in range(5)]


def test_directories_under_5_symbols_pool_into_misc():
    chunks = split_context_by_directory(context(symbols_in("a", 5) + symbols_in("b", 4) + symbols_in("c", 1)))

    assert labels(chunks) == ["PR #9 [(misc)]", "PR #9 [a]"]
    assert [s["id"] for s in chunks[0].changed_symbols] == ["b:0", "b:1", "b:2", "b:3", "c:0"]


def test_top_level_files_group_as_root():
    chunks = split_context_by_directory(context(symbols_in("", 5)))

    assert labels(chunks) == ["PR #9 [(root)]"]


def test_each_changed_file_goes_to_its_directorys_chunk_or_else_to_misc():
    files = ["shop/cart/f0.py", "lib/f0.py", "docs/guide.md"]
    chunks = split_context_by_directory(context(symbols_in("shop/cart", 5) + symbols_in("lib", 1), files))

    assert {c.scope_description: c.changed_files for c in chunks} == {
        "PR #9 [(misc)]": ["lib/f0.py", "docs/guide.md"],
        "PR #9 [shop/cart]": ["shop/cart/f0.py"],
    }


def test_each_chunk_keeps_the_code_context_of_its_own_symbols():
    symbols = symbols_in("a", 5) + symbols_in("b", 5)
    code = [symbols[0], symbols[7], {"id": "elsewhere"}]
    chunks = split_context_by_directory(context(symbols, code=code))

    for chunk, expected in zip(chunks, ([symbols[0]], [symbols[7]]), strict=True):
        assert chunk.entry_points == chunk.key_functions == chunk.helper_metadata == expected


def test_every_chunk_carries_the_whole_contexts_graph_aggregates_and_intent():
    ctx = context(symbols_in("a/b", 5) + symbols_in("c/d", 5))

    for chunk in split_context_by_directory(ctx):
        for name in ("blast_radius", "processes", "communities", "commit_messages", "pr_comments", "intent_results"):
            assert getattr(chunk, name) == getattr(ctx, name)
        assert chunk.pr_description == "body"


def test_a_directory_over_500_symbols_splits_one_level_deeper(caplog):
    ctx = context(symbols_in("big/pkg/one", 300) + symbols_in("big/pkg/two", 250))
    with caplog.at_level(logging.INFO, logger=assembler.__name__):
        chunks = split_context_by_directory(ctx)

    assert labels(chunks) == ["PR #9 [big/pkg] [big/pkg/one]", "PR #9 [big/pkg] [big/pkg/two]"]
    assert [r.getMessage() for r in caplog.records] == ["Chunk [big/pkg] has 550 symbols, splitting deeper (depth 3)"]


def test_a_directory_of_exactly_500_symbols_stays_whole():
    chunks = split_context_by_directory(context(symbols_in("big/pkg/one", 250) + symbols_in("big/pkg/two", 250)))

    assert labels(chunks) == ["PR #9 [big/pkg]"]


def test_an_oversized_directory_that_cannot_split_stops_at_depth_5():
    chunks = split_context_by_directory(context(symbols_in("a/b", 501)))

    assert labels(chunks) == ["PR #9 [a/b] [a/b] [a/b] [a/b]"]
