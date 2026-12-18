"""Parse once per build: the session cache and its effect on a real build."""

from __future__ import annotations

import contextlib
from collections import Counter
from pathlib import Path

import tree_sitter_python
from tree_sitter import Language, Parser

import pipeline.parse_cache as pc
from code_intel.tests.differential import INITIAL_FILES, Repo, build, load

PY = Language(tree_sitter_python.language())


def test_cache_is_per_content_and_grammar_inside_a_session() -> None:
    a, b = Parser(PY), Parser(PY)
    with pc.parse_session() as session:
        t1 = pc.cached_parse(a, b"def total():\n    return 1\n")
        t2 = pc.cached_parse(b, b"def total():\n    return 1\n")  # another parser, same grammar
        t3 = pc.cached_parse(a, b"def total():\n    return 2\n")  # edited content
        assert t1 is t2 and t3 is not t1
        assert (session.misses, session.hits) == (2, 1)
        with pc.parse_session() as inner:  # re-entrant: same session
            assert inner is session
            assert pc.cached_parse(a, b"def total():\n    return 2\n") is t3
    assert pc._session is None


def test_no_caching_outside_a_session() -> None:
    p = Parser(PY)
    assert pc.cached_parse(p, b"x = 1\n") is not pc.cached_parse(p, b"x = 1\n")
    assert pc._session is None


def test_session_ends_even_if_the_build_fails() -> None:
    @pc.with_parse_session
    def boom() -> None:
        assert pc._session is not None
        raise RuntimeError("build failed")

    with contextlib.suppress(RuntimeError):
        boom()
    assert pc._session is None


def _graph_fingerprint(db: Path) -> tuple[Counter, Counter]:
    g = load(db)
    nodes = Counter((n.id, n.kind, n.file_path, n.start_line, n.end_line) for n in g.iter_nodes())
    edges = Counter(
        (e.source_id, e.target_id, e.type, round(e.confidence, 3), (e.metadata or {}).get("resolution_tier")) for e in g.iter_edges()
    )
    return nodes, edges


def test_build_parses_each_file_once_and_graph_is_unchanged(tmp_path: Path, monkeypatch) -> None:
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
        monkeypatch.delenv(key, raising=False)
    repo = Repo(tmp_path / "repo")
    for rel, text in INITIAL_FILES.items():
        repo.write(rel, text)
    repo.commit("initial shop")

    sessions: list[pc._Session] = []
    real_session = pc.parse_session

    @contextlib.contextmanager
    def recording_session():
        with real_session() as s:
            sessions.append(s)
            yield s

    monkeypatch.setattr(pc, "parse_session", recording_session)
    build(repo.path, tmp_path / "cached" / "graph.db", incremental=False)
    assert len(sessions) == 1
    s = sessions[0]
    distinct_py = {text for rel, text in INITIAL_FILES.items() if rel.endswith(".py")}
    assert s.misses == len(distinct_py)  # every distinct Python file parsed exactly once
    assert s.hits >= 2 * s.misses  # later stages reuse the trees

    @contextlib.contextmanager
    def no_session():
        yield None

    monkeypatch.setattr(pc, "parse_session", no_session)  # cached_parse then parses every time
    build(repo.path, tmp_path / "uncached" / "graph.db", incremental=False)

    assert _graph_fingerprint(tmp_path / "cached" / "graph.db") == _graph_fingerprint(tmp_path / "uncached" / "graph.db")


def test_nested_build_does_not_evict_its_callers_trees() -> None:
    parser = Parser(PY)
    source = b"x = 1\n"
    with pc.parse_session():
        tree = pc.cached_parse(parser, source)
        pc.with_parse_session(pc.release_build_trees)()
        assert pc.cached_parse(parser, source) is tree


def test_full_and_incremental_release_before_graph_analysis(tmp_path, monkeypatch) -> None:
    from code_intel.graph import KnowledgeGraph

    repo = Repo(tmp_path / "repo")
    for name in ("cart", "pricing", "tax", "stock", "order", "receipt"):
        repo.write(f"{name}.py", f"def {name}_count(): return 1\n")
    repo.commit("add shop")
    db = tmp_path / "state" / "graph.db"
    seen = []
    canonicalize = KnowledgeGraph.canonicalize_order

    def check(graph, *, normalize=False):
        session = pc._session
        assert session is not None and session.misses > 0
        assert not session.trees
        seen.append(session.misses)
        return canonicalize(graph, normalize=normalize)

    monkeypatch.setattr(KnowledgeGraph, "canonicalize_order", check)
    build(repo.path, db, incremental=False)
    repo.write("cart.py", "def cart_count(): return 2\n")
    repo.commit("edit one function")
    assert "Incremental build complete" in build(repo.path, db, incremental=True)
    assert len(seen) == 2
