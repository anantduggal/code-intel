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


def place(path: Path) -> str:
    """Where the file lies in the state folder: a revision's own ``graph.db`` is another one."""
    return Path(path).as_posix().split("/.code-intel/")[-1]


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
            calls.append(("load", place(path)))
            return Index()

    class Adapter:
        def __init__(self, path: Path) -> None:
            calls.append(("adapter", place(path)))

        def init_db(self, read_only: bool = False) -> None:
            calls.append(("init_db", read_only))

    def staleness(project_dir: str, db_path: Path) -> tuple[bool, int]:
        calls.append(("staleness", place(db_path)))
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
    monkeypatch.setattr(code_intel.db, "GraphStore", Adapter)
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


@pytest.mark.parametrize("event", [{"tool_name": "Bash", "tool_input": {"command": "ls"}}, "not a dict"])
def test_the_setup_prompt_makes_its_folder_and_does_not_depend_on_the_call(tmp_path: Path, engines, event: Any) -> None:
    new = tmp_path / "new" / "project"
    assert aug.augment_tool_call(event, str(new)) == PROMPT
    assert (new / ".code-intel" / ".hook_prompted").is_file()


def test_what_was_said_once_is_noted_in_the_state_folder_not_the_revision(project: Path, engines, monkeypatch) -> None:
    """Else each build would have it said again."""
    rev = publish(project, monkeypatch, files=False)
    assert hook(project, pattern="apply_discount") == PROMPT
    publish(project, monkeypatch)
    engines["hits"], engines["stale"] = ids(1), (True, 3)
    assert (hook(project, pattern="apply_discount") or "").startswith("Warning")
    assert {".hook_prompted", ".staleness_warned"} <= {path.name for path in (project / ".code-intel").iterdir()}
    assert not [path for path in rev.iterdir() if path.name.startswith(".")]


# ---------------------------------------------------------------------------------------------------- the gate


@pytest.mark.parametrize(
    "event",
    [
        {"tool_name": "Bash", "tool_input": {"command": "ls"}},
        {"tool_name": "Bash", "tool_input": {"command": "rm apply_discount"}},
        {"tool_name": "Bash", "tool_input": {"command": "   "}},
        {"tool_name": "Read", "tool_input": {"file_path": "apply_discount"}},
        {"tool_name": "Grep", "tool_input": {}},
        {"tool_input": {"pattern": "apply_discount"}},
    ],
)
def test_a_call_that_asks_for_nothing_loads_nothing(project: Path, engines, calls: Calls, event: dict[str, Any]) -> None:
    assert aug.augment_tool_call(event, str(project)) is None
    (project / ".code-intel" / "names.json").unlink()  # an older index: then the whole query is searched, but never an empty one
    assert aug.augment_tool_call(event, str(project)) is None
    assert calls == []


def test_a_query_naming_no_defined_symbol_gets_nothing_and_loads_nothing(project: Path, engines, calls: Calls) -> None:
    assert hook(project, pattern="TODO") is None
    (project / ".code-intel" / "names.json").write_text(json.dumps({"names": {}}))  # an index of no names is not one without names
    assert hook(project, pattern="apply_discount") is None
    assert calls == []


def test_an_index_without_names_searches_the_whole_query_and_prefers_no_hit(project: Path, engines, calls: Calls) -> None:
    (project / ".code-intel" / "names.json").unlink()
    engines["hits"] = [("a.py:other_fn:Function", 3.0), ("b.py:place:Method", 2.0)]
    hook(project, pattern="place other")
    assert calls[1] == ("search", "place other", 10)
    assert kept(calls) == ["a.py:other_fn:Function", "b.py:place:Method"]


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


def test_a_glob_pattern_may_name_a_rare_plain_word(project: Path, engines, calls: Calls) -> None:
    (project / ".code-intel" / "names.json").write_text(json.dumps({"names": {"checkout": 1}}))
    hook(project, "Glob", pattern="**/checkout*.py")
    assert ("search", "checkout", 10) in calls


# ---------------------------------------------------------------------------------------------------- the hits kept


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


OTHERS = [i for i, _ in ids(6)]


@pytest.mark.parametrize(
    ("query", "hits", "expect"),
    [
        pytest.param(
            "OrderService.place apply_discount",
            [*ids(6)[:3], ("shop/orders.py:OrderService.place:Method", 1.5), *ids(6)[3:], ("shop/promo.py:apply_discount:Function", 1.2)],
            ["shop/orders.py:OrderService.place:Method", "shop/promo.py:apply_discount:Function", *OTHERS[:3]],
            id="definitions of the named symbols first, then five at most",
        ),
        pytest.param(
            "apply_discount",
            [("a.py:low:Function", 0.99), ("a.py:nan:Function", float("nan")), ("a.py:least:Function", 1.0), ("a.py:high:Function", 3.0)],
            ["a.py:least:Function", "a.py:high:Function"],
            id="from the least score on, in the order of the engine",
        ),
        pytest.param(
            "apply_discount", [*ids(5), ("shop/promo.py:apply_discount:Function", 0.5)], OTHERS[:5], id="a low hit takes no place"
        ),
        pytest.param(
            "OrderService.place",
            [
                ("a.py:displace:Function", 3.0),
                ("a.py:Other.place_x:Method", 3.0),
                ("a.py:x:y:z", 2.0),
                ("nocolon", 2.0),
                ("x.py:place", 2.0),
                ("b.py:OTHER.PLACE:Method", 1.0),
                ("C:/shop/c.py:Cart.place:Method", 1.0),
            ],
            [
                "b.py:OTHER.PLACE:Method",
                "C:/shop/c.py:Cart.place:Method",
                "a.py:displace:Function",
                "a.py:Other.place_x:Method",
                "a.py:x:y:z",
            ],
            id="named by the last part of the name between the colons, in any case",
        ),
        pytest.param(
            "Cart", [("a.py:other:Function", 3.0), ("b.py:Cart:Class", 2.0)], ["b.py:Cart:Class", "a.py:other:Function"], id="a class"
        ),
    ],
)
def test_the_hits_kept(project: Path, engines, calls: Calls, query: str, hits: list[tuple[str, float]], expect: list[str]) -> None:
    engines["hits"] = hits
    assert hook(project, pattern=query) == "CONTEXT"
    assert kept(calls) == expect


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


# ---------------------------------------------------------------------------------------------------- the graph


def test_the_graph_is_read_after_staleness_with_the_kept_ids_and_never_written(project: Path, engines, calls: Calls) -> None:
    engines["hits"] = ids(2)
    assert hook(project, pattern="apply_discount") == "CONTEXT"
    found = [i for i, _ in ids(2)]
    assert calls[2:] == [("staleness", "graph.db"), ("adapter", "graph.db"), ("init_db", True), ("enrich", found), ("format", found)]


def test_no_context_means_nothing_to_inject_and_the_warning_is_spent(project: Path, engines) -> None:
    engines["hits"], engines["stale"], engines["context"] = ids(1), (True, 2), ""
    assert hook(project, pattern="apply_discount") is None
    assert (project / ".code-intel" / ".staleness_warned").exists()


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
    read = [(call[0], call[1]) for call in calls if call[0] in ("load", "staleness", "adapter")]
    assert read == [("load", "graphs/r1/bm25_index.json"), ("staleness", "graphs/r1/graph.db"), ("adapter", "graphs/r1/graph.db")]


# ---------------------------------------------------------------------------------------------------- failures


GOOD = {"tool_name": "Grep", "tool_input": {"pattern": "apply_discount"}}


@pytest.mark.parametrize(
    ("event", "stale"),
    [
        ("not a dict", (False, 0)),
        ({"tool_name": "Grep", "tool_input": None}, (False, 0)),
        (GOOD, OSError("git is gone")),
        (GOOD, (True, None)),  # fails on the comparison
    ],
)
def test_any_failure_is_swallowed(project: Path, engines, event: Any, stale: Any) -> None:
    engines["hits"], engines["stale"] = ids(1), stale
    assert aug.augment_tool_call(event, str(project)) is None


def test_an_index_that_cannot_be_read_is_swallowed(project: Path, engines, monkeypatch: pytest.MonkeyPatch) -> None:
    def unreadable(path: Path) -> None:
        raise OSError("unreadable index")

    monkeypatch.setattr(search.bm25.BM25Index, "load", unreadable)
    assert hook(project, pattern="apply_discount") is None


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
