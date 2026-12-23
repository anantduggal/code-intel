"""The hook's pipeline, step by step: the setup prompt, the gate, the BM25 hits kept, the staleness banner, the graph.

Every engine is a stand-in, so each test pins one rule of ``augment_tool_call`` and runs in milliseconds;
test_hook_gate.py runs the real engines end to end.
"""

from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path
from typing import Any

import pytest

import code_intel.agent.augmentation as aug
import code_intel.db
import search.bm25

PROMPT = "Code intelligence graph not found. Run `code-intel build` to enable."
NAMES = {"apply_discount": 1, "orderservice": 1, "place": 1, "cart": 4}


class Calls(list):
    """What the stand-ins were asked, in order."""


@pytest.fixture()
def calls() -> Calls:
    return Calls()


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    state = tmp_path / ".code-intel"
    state.mkdir()
    (state / "graph.db").write_text("")
    (state / "bm25_index.json").write_text("")
    (state / "names.json").write_text(json.dumps({"names": NAMES}))
    return tmp_path


@pytest.fixture()
def engines(monkeypatch: pytest.MonkeyPatch, calls: Calls) -> dict[str, Any]:
    """Stand-ins for BM25, staleness, the database and the formatter; tests change ``hits``, ``stale``, ``context``."""
    knobs: dict[str, Any] = {"hits": [], "stale": (False, 0), "context": "CONTEXT"}

    class Index:
        def search(self, query: str, top_k: int) -> list[tuple[str, float]]:
            calls.append(("search", query, top_k))
            return list(knobs["hits"])

    class BM25:
        @staticmethod
        def load(path: Path) -> Index:
            calls.append(("load", Path(path).name))
            return Index()

    class Adapter:
        def __init__(self, path: Path) -> None:
            calls.append(("adapter", Path(path).name))

        def init_db(self, read_only: bool = False) -> None:
            calls.append(("init_db", read_only))

    def staleness(project_dir: str, db_path: Path) -> tuple[bool, int]:
        calls.append(("staleness", Path(db_path).name))
        if isinstance(knobs["stale"], Exception):
            raise knobs["stale"]
        return knobs["stale"]

    def enrich(adapter: Any, ids: list[str]) -> dict[str, Any]:
        calls.append(("enrich", list(ids)))
        return {i: {} for i in ids}

    def fmt(enriched: dict[str, Any]) -> str:
        calls.append(("format", list(enriched)))
        return knobs["context"]

    monkeypatch.setattr(search.bm25, "BM25Index", BM25)
    monkeypatch.setattr(code_intel.db, "KuzuAdapter", Adapter)
    monkeypatch.setattr(aug, "check_staleness", staleness)
    monkeypatch.setattr(aug, "enrich_symbols", enrich)
    monkeypatch.setattr(aug, "format_augmented_context", fmt)
    return knobs


def hook(project: Path, tool: str = "Grep", **tool_input: str) -> str | None:
    return aug.augment_tool_call({"tool_name": tool, "tool_input": tool_input}, str(project))


def ids(n: int, name: str = "helper") -> list[tuple[str, float]]:
    return [(f"src/m{i}.py:{name}{i}:Function", 5.0 - i * 0.1) for i in range(n)]


def kept(calls: Calls) -> list[str]:
    """The ids the graph was asked about."""
    return next(c[1] for c in calls if c[0] == "enrich")


def publish(project: Path, monkeypatch: pytest.MonkeyPatch, *, files: bool = True) -> Path:
    """Point the reader at a published revision (with an index of its own unless ``files`` is False)."""
    rev = project / ".code-intel" / "graphs" / "r1"
    if files:
        rev.mkdir(parents=True)
        for name in ("graph.db", "bm25_index.json"):
            (rev / name).write_text("")
        (rev / "names.json").write_text(json.dumps({"names": NAMES}))
    import code_intel.freshness.revisions as revisions

    monkeypatch.setattr(revisions, "resolve_graph", lambda db: rev / Path(db).name)
    return rev


# ---------------------------------------------------------------------------------------------------- no index


@pytest.mark.parametrize("missing", ["graph.db", "bm25_index.json"])
def test_without_an_index_the_setup_prompt_shows_once(project: Path, engines, calls: Calls, missing: str) -> None:
    (project / ".code-intel" / missing).unlink()
    assert hook(project, pattern="apply_discount") == PROMPT
    assert (project / ".code-intel" / ".hook_prompted").exists()
    assert hook(project, pattern="apply_discount") is None
    assert calls == []


def test_the_setup_prompt_makes_the_state_folder(tmp_path: Path, engines, calls: Calls) -> None:
    assert hook(tmp_path, pattern="apply_discount") == PROMPT
    assert (tmp_path / ".code-intel" / ".hook_prompted").is_file()


def test_the_setup_prompt_does_not_depend_on_the_call(tmp_path: Path, engines) -> None:
    assert hook(tmp_path, "Bash", command="ls") == PROMPT


def test_the_setup_prompt_shows_even_for_a_malformed_event(tmp_path: Path, engines) -> None:
    assert aug.augment_tool_call("not a dict", str(tmp_path)) == PROMPT  # type: ignore[arg-type]


def test_the_setup_prompt_makes_a_missing_project_folder(tmp_path: Path, engines) -> None:
    assert hook(tmp_path / "new" / "proj", pattern="apply_discount") == PROMPT
    assert (tmp_path / "new" / "proj" / ".code-intel" / ".hook_prompted").is_file()


def test_the_prompt_marker_lives_in_the_state_folder_not_the_revision(project: Path, engines, monkeypatch) -> None:
    rev = publish(project, monkeypatch, files=False)
    assert hook(project, pattern="apply_discount") == PROMPT
    assert (project / ".code-intel" / ".hook_prompted").is_file()
    assert not rev.exists()


# ---------------------------------------------------------------------------------------------------- the gate


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [("Bash", {"command": "ls -la"}), ("Bash", {"command": "   "}), ("Read", {"file_path": "x.py"}), ("Grep", {})],
)
def test_a_call_with_no_query_gets_nothing_and_loads_nothing(project: Path, engines, calls: Calls, tool, tool_input) -> None:
    assert hook(project, tool, **tool_input) is None
    assert calls == []


def test_an_event_without_a_tool_name_gets_nothing(project: Path, engines, calls: Calls) -> None:
    assert aug.augment_tool_call({"tool_input": {"pattern": "apply_discount"}}, str(project)) is None
    assert calls == []


def test_an_empty_query_is_never_searched_even_without_names(project: Path, engines, calls: Calls) -> None:
    (project / ".code-intel" / "names.json").unlink()
    assert hook(project, "Bash", command="ls") is None
    assert calls == []


def test_a_query_naming_no_defined_symbol_gets_nothing_and_loads_nothing(project: Path, engines, calls: Calls) -> None:
    assert hook(project, pattern="TODO") is None
    assert calls == []


def test_only_the_symbol_words_are_searched(project: Path, engines, calls: Calls) -> None:
    hook(project, "Bash", command="pytest -k OrderService.place apply_discount -x")
    assert calls[:2] == [("load", "bm25_index.json"), ("search", "OrderService.place apply_discount", 10)]


def test_shell_plain_words_are_not_names_but_search_words_are(project: Path, engines, calls: Calls) -> None:
    assert hook(project, "Bash", command="git cart") is None  # "cart" is too common to be a name anyway
    (project / ".code-intel" / "names.json").write_text(json.dumps({"names": {"checkout": 1}}))
    assert hook(project, "Bash", command="git checkout main") is None  # a subcommand
    assert calls == []
    hook(project, "Grep", pattern="checkout")  # a rare name searched for on purpose
    assert calls[1] == ("search", "checkout", 10)


def test_an_index_without_names_searches_the_whole_query(project: Path, engines, calls: Calls) -> None:
    (project / ".code-intel" / "names.json").unlink()
    hook(project, pattern="TODO later")
    assert calls[1] == ("search", "TODO later", 10)


def test_a_glob_pattern_may_name_a_rare_plain_word(project: Path, engines, calls: Calls) -> None:
    (project / ".code-intel" / "names.json").write_text(json.dumps({"names": {"checkout": 1}}))
    hook(project, "Glob", pattern="**/checkout*.py")
    assert ("search", "checkout", 10) in calls


def test_an_empty_names_file_gates_everything_out(project: Path, engines, calls: Calls) -> None:
    (project / ".code-intel" / "names.json").write_text(json.dumps({"names": {}}))
    assert hook(project, pattern="apply_discount") is None
    assert calls == []


# ---------------------------------------------------------------------------------------------------- the hits kept


def test_hits_below_the_minimum_score_are_dropped(project: Path, engines, calls: Calls) -> None:
    engines["hits"] = [("a.py:low:Function", aug._MIN_SCORE - 0.01), ("a.py:ok:Function", aug._MIN_SCORE)]
    hook(project, pattern="apply_discount")
    assert ("enrich", ["a.py:ok:Function"]) in calls


def test_no_hit_above_the_minimum_ends_before_staleness_and_the_graph(project: Path, engines, calls: Calls) -> None:
    engines["hits"] = [("a.py:low:Function", 0.5)]
    assert hook(project, pattern="apply_discount") is None
    assert [c[0] for c in calls] == ["load", "search"]


def test_the_graph_of_another_repository_is_as_none(project: Path, engines, calls: Calls, git_repo) -> None:
    for name in ("mine", "other"):
        git_repo(name).commit(name)
    mine, other = project / "mine", project / "other"
    shutil.copytree(project / ".code-intel", mine / ".code-intel")
    (mine / ".code-intel" / "manifest.json").write_text(json.dumps({"repo_root": str(other), "be_commit_sha": ""}))
    engines["hits"] = [("a.py:low:Function", 9.0)]
    assert hook(mine, pattern="apply_discount") == PROMPT
    assert [c[0] for c in calls] == ["load", "search"]


def test_definitions_of_the_named_symbols_come_first_then_the_cap(project: Path, engines, calls: Calls) -> None:
    others = ids(6)
    named = [("shop/orders.py:OrderService.place:Method", 1.5), ("shop/promo.py:apply_discount:Function", 1.2)]
    engines["hits"] = others[:3] + named[:1] + others[3:] + named[1:]
    hook(project, pattern="OrderService.place apply_discount")
    kept = next(c[1] for c in calls if c[0] == "enrich")
    assert kept == [named[0][0], named[1][0], *(i for i, _ in others[:3])]
    assert len(kept) == aug._MAX_RESULTS


def test_a_name_matches_case_blind_and_by_its_last_part_only(project: Path, engines, calls: Calls) -> None:
    engines["hits"] = [
        ("a.py:Other.place_x:Method", 3.0),
        ("a.py:x:y:z", 2.0),
        ("b.py:OTHER.PLACE:Method", 1.0),
        ("C:/shop/c.py:Cart.place:Method", 1.0),
    ]  # a colon in the path: the name is the middle part
    hook(project, pattern="OrderService.place")
    assert next(c[1] for c in calls if c[0] == "enrich") == [
        "b.py:OTHER.PLACE:Method",
        "C:/shop/c.py:Cart.place:Method",
        "a.py:Other.place_x:Method",
        "a.py:x:y:z",
    ]


def test_a_nan_score_is_dropped(project: Path, engines, calls: Calls) -> None:
    engines["hits"] = [("a.py:nan:Function", float("nan")), ("a.py:ok:Function", 2.0)]
    hook(project, pattern="apply_discount")
    assert kept(calls) == ["a.py:ok:Function"]


def test_a_low_scoring_named_hit_takes_no_place_in_the_cap(project: Path, engines, calls: Calls) -> None:
    engines["hits"] = [*ids(5), ("shop/promo.py:apply_discount:Function", 0.5)]
    hook(project, pattern="apply_discount")
    assert kept(calls) == [i for i, _ in ids(5)]


def test_the_engine_order_is_kept_within_each_group(project: Path, engines, calls: Calls) -> None:
    engines["hits"] = [("a.py:low:Function", 1.5), ("a.py:high:Function", 3.0)]
    hook(project, pattern="apply_discount")
    assert kept(calls) == ["a.py:low:Function", "a.py:high:Function"]


def test_ids_without_three_parts_are_never_named(project: Path, engines, calls: Calls) -> None:
    engines["hits"] = [("nocolon", 3.0), ("x.py:place", 2.5), ("b.py:place:Method", 1.0)]
    assert hook(project, pattern="OrderService.place") == "CONTEXT"
    assert kept(calls) == ["b.py:place:Method", "nocolon", "x.py:place"]


def test_a_capitalized_query_word_is_preferred_case_blind(project: Path, engines, calls: Calls) -> None:
    engines["hits"] = [("a.py:other:Function", 3.0), ("b.py:Cart:Class", 2.0)]
    hook(project, pattern="Cart")
    assert kept(calls) == ["b.py:Cart:Class", "a.py:other:Function"]


def test_a_name_that_only_ends_with_the_word_is_not_named(project: Path, engines, calls: Calls) -> None:
    engines["hits"] = [("a.py:displace:Function", 3.0), ("b.py:place:Method", 2.0)]
    hook(project, pattern="OrderService.place")
    assert kept(calls) == ["b.py:place:Method", "a.py:displace:Function"]


def test_without_names_no_hit_is_preferred(project: Path, engines, calls: Calls) -> None:
    (project / ".code-intel" / "names.json").unlink()
    engines["hits"] = [("a.py:other_fn:Function", 3.0), ("b.py:place:Method", 2.0)]
    hook(project, pattern="place other")
    assert kept(calls) == ["a.py:other_fn:Function", "b.py:place:Method"]


# ---------------------------------------------------------------------------------------------------- staleness


@pytest.mark.parametrize(
    ("behind", "banner"),
    [
        (3, "Warning: Graph is 3 commits behind HEAD.\n\n"),
        (20, "Warning: Graph is 20 commits behind HEAD.\n\n"),
        (21, "Warning: Graph is 21 commits behind HEAD. Consider running `code-intel build` to refresh.\n\n"),
    ],
)
def test_a_stale_graph_is_announced_once(project: Path, engines, behind: int, banner: str) -> None:
    engines["hits"], engines["stale"] = ids(1), (True, behind)
    assert hook(project, pattern="apply_discount") == banner + "CONTEXT"
    assert (project / ".code-intel" / ".staleness_warned").exists()
    assert hook(project, pattern="apply_discount") == "CONTEXT"


def test_a_fresh_graph_has_no_banner(project: Path, engines) -> None:
    engines["hits"], engines["stale"] = ids(1), (False, 50)
    assert hook(project, pattern="apply_discount") == "CONTEXT"
    assert not (project / ".code-intel" / ".staleness_warned").exists()


def test_the_banner_is_spent_even_when_there_is_no_context(project: Path, engines, calls: Calls) -> None:
    engines["hits"], engines["stale"], engines["context"] = ids(1), (True, 2), ""
    assert hook(project, pattern="apply_discount") is None
    assert (project / ".code-intel" / ".staleness_warned").exists()


def test_the_staleness_marker_lives_in_the_state_folder_not_the_revision(project: Path, engines, monkeypatch) -> None:
    rev = publish(project, monkeypatch)
    engines["hits"], engines["stale"] = ids(1), (True, 3)
    assert (hook(project, pattern="apply_discount") or "").startswith("Warning")
    assert (project / ".code-intel" / ".staleness_warned").exists()
    assert not (rev / ".staleness_warned").exists()


# ---------------------------------------------------------------------------------------------------- the graph


def test_the_graph_is_read_only_after_staleness_with_the_kept_ids(project: Path, engines, calls: Calls) -> None:
    engines["hits"] = ids(2)
    assert hook(project, pattern="apply_discount") == "CONTEXT"
    assert [c for c in calls if c[0] != "search"] == [
        ("load", "bm25_index.json"),
        ("staleness", "graph.db"),
        ("adapter", "graph.db"),
        ("init_db", True),
        ("enrich", [i for i, _ in ids(2)]),
        ("format", [i for i, _ in ids(2)]),
    ]


def test_no_context_means_nothing_to_inject(project: Path, engines) -> None:
    engines["hits"], engines["context"] = ids(1), ""
    assert hook(project, pattern="apply_discount") is None


def test_the_published_revision_is_read(project: Path, engines, calls: Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    rev = project / ".code-intel" / "graphs" / "r1"
    rev.mkdir(parents=True)
    (rev / "graph.db").write_text("")
    (rev / "bm25_index.json").write_text("")
    (rev / "names.json").write_text(json.dumps({"names": {"only_here": 1}}))
    import code_intel.freshness.revisions as revisions

    monkeypatch.setattr(revisions, "resolve_graph", lambda db: rev / Path(db).name)
    engines["hits"] = ids(1)
    assert hook(project, pattern="apply_discount") is None  # gated by the revision's names, not the state folder's
    assert hook(project, pattern="only_here") == "CONTEXT"


# ---------------------------------------------------------------------------------------------------- failures


def test_any_failure_is_swallowed(project: Path, engines) -> None:
    engines["hits"], engines["stale"] = ids(1), RuntimeError("git is gone")
    assert hook(project, pattern="apply_discount") is None


def test_a_malformed_event_is_swallowed(project: Path, engines) -> None:
    assert aug.augment_tool_call("not a dict", str(project)) is None  # type: ignore[arg-type]
    assert aug.augment_tool_call({"tool_name": "Grep", "tool_input": None}, str(project)) is None


class _UnreadableIndex:
    @staticmethod
    def load(path: Path) -> None:
        raise OSError("unreadable index")


@pytest.mark.parametrize("where", ["index", "behind_unknown"])
def test_other_failures_are_swallowed_too(project: Path, engines, monkeypatch, where: str) -> None:
    engines["hits"] = ids(1)
    if where == "index":
        monkeypatch.setattr(search.bm25, "BM25Index", _UnreadableIndex)
    else:
        engines["stale"] = (True, None)  # fails on the comparison, after the marker is written
    assert hook(project, pattern="apply_discount") is None
    assert (project / ".code-intel" / ".staleness_warned").exists() == (where == "behind_unknown")


def test_a_failure_is_logged_once_at_debug_with_its_traceback(project: Path, engines, caplog) -> None:
    engines["hits"], engines["stale"] = ids(1), RuntimeError("git is gone")
    with caplog.at_level(logging.DEBUG, logger=aug.__name__):
        assert hook(project, pattern="apply_discount") is None
    records = [r for r in caplog.records if r.name == aug.__name__]
    assert [(r.levelno, r.getMessage()) for r in records] == [(logging.DEBUG, "augment_tool_call failed")]
    assert records[0].exc_info is not None and records[0].exc_info[0] is RuntimeError


def test_an_interrupt_is_not_swallowed(project: Path, engines, monkeypatch) -> None:
    engines["hits"] = ids(1)

    def interrupted(project_dir: str, db_path: Path) -> tuple[bool, int]:
        raise KeyboardInterrupt

    monkeypatch.setattr(aug, "check_staleness", interrupted)
    with pytest.raises(KeyboardInterrupt):
        hook(project, pattern="apply_discount")
