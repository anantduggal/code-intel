"""Graph reuse must preserve review evidence, including multiplicity, order and the base."""

import json
from collections import Counter

import pytest

from code_intel.constants import EdgeType
from code_intel.review.snapshot import WORKTREE, SnapshotBuilder, tree_id


@pytest.fixture(autouse=True)
def default_mode(monkeypatch):
    monkeypatch.delenv("CODE_INTEL_REVIEW_AT_ONCE", raising=False)


def _history(git_repo):
    repo = git_repo()
    repo.write("lib.py", "def cost():\n    return 1\n")
    repo.write("a.py", "from lib import cost\n\ndef a():\n    return cost() + cost()\n")
    repo.write("b.py", "from lib import cost\n\ndef b():\n    return cost()\n")
    first = repo.commit("three sites")
    repo.write("a.py", "from lib import cost\n\ndef a():\n    return cost() * cost()\n")
    second = repo.commit("first caller changes")
    repo.move("lib.py", "new name.py")
    repo.remove("b.py")
    third = repo.commit("move and remove")
    return repo, first, second, third


def _shape(graph):
    rows = [json.dumps(vars(e), sort_keys=True) for e in graph.iter_edges()]
    nodes = {n.id: json.dumps(vars(n), sort_keys=True) for n in graph.iter_nodes()}
    callers = [e.source_id for e in graph.iter_edges() if e.type == EdgeType.CALLS]
    return nodes, Counter(rows), callers, graph._type_sources.copy()


def _clean(repo, ref):
    with SnapshotBuilder(repo.path) as builder:
        return _shape(builder.at(ref).graph)


def test_no_cache_still_edits_once_without_mutating_the_base(git_repo):
    repo, base, head, _ = _history(git_repo)
    events = []
    with SnapshotBuilder(repo.path, log=events.append) as builder:
        before, after, _ = builder.pair(base, head)
    assert sum(e.startswith("Full review build") for e in events) == 1
    assert f"Review graph refreshed from {base[:12]} to {head[:12]}" in events
    assert _shape(before.graph) == _clean(repo, base)
    assert _shape(after.graph) == _clean(repo, head)
    assert len(after.graph.get_edges(EdgeType.CALLS)) == 3


def test_missing_base_then_head_are_two_edits_and_repeat_is_two_hits(git_repo, tmp_path):
    repo, first, base, head = _history(git_repo)
    events = []
    cache = tmp_path / "cache"
    with SnapshotBuilder(repo.path, cache, events.append) as builder:
        builder.at(first)
        events.clear()
        before, after, _ = builder.pair(base, head)
        assert len([e for e in events if e.startswith("Review graph refreshed")]) == 2
        assert _shape(before.graph) == _clean(repo, base)
        assert _shape(after.graph) == _clean(repo, head)
        events.clear()
        builder.pair(base, head)
        assert [e.split()[-1] for e in events] == [base[:12], head[:12]]


def test_nearest_reachable_tree_wins_and_corrupt_hit_is_skipped(git_repo, tmp_path):
    repo, first, second, target = _history(git_repo)
    repo.git("checkout", "-qb", "sibling", first)
    repo.write("sibling.py", "sibling = True\n")
    sibling = repo.commit("unrelated")
    cache = tmp_path / "cache"
    events = []
    with SnapshotBuilder(repo.path, cache, events.append) as builder:
        for ref in (first, second, sibling):
            builder.at(ref)
        events.clear()
        builder.at(target)
        assert f"Review graph refreshed from {second[:12]} to {target[:12]}" in events
        for ref in (target, second):
            (cache / f"{tree_id(repo.path, ref)}-{builder._version}.pickle").write_bytes(b"corrupt")
        events.clear()
        result = builder.at(target)
        assert f"Review graph refreshed from {first[:12]} to {target[:12]}" in events
        assert _shape(result.graph) == _clean(repo, target)


def test_worktree_adds_untracked_sources_without_publishing_a_dirty_graph(git_repo, tmp_path):
    repo, _, _, head = _history(git_repo)
    repo.write("lib.py", "def cost():\n    return 2\n")
    events = []
    cache = tmp_path / "cache"
    with SnapshotBuilder(repo.path, cache, events.append) as builder:
        _, dirty, _ = builder.pair(head, WORKTREE)
        assert _shape(dirty.graph) == _clean(repo, WORKTREE)
    assert f"Review graph refreshed from {head[:12]} to WORKTREE" in events
    assert len(list(cache.glob("*.pickle"))) == 1


@pytest.mark.parametrize(("path", "reason"), [(".gitattributes", "export rules"), ("new.ts", "changed language")])
def test_unsupported_edits_explain_the_full_build(git_repo, path, reason):
    repo, _, _, base = _history(git_repo)
    repo.write(path, "")
    head = repo.commit("input changes")
    events = []
    with SnapshotBuilder(repo.path, log=events.append) as builder:
        _, after, _ = builder.pair(base, head)
    assert any(e.startswith(f"Full review build for {head[:12]}") and reason in e for e in events)
    assert _shape(after.graph) == _clean(repo, head)


def test_unrelated_typescript_keeps_python_receiver_dependencies_across_edits(git_repo, tmp_path):
    repo = git_repo()
    repo.write("src/client.ts", "export const version = 1;\n")
    for name in ("first", "second"):
        repo.write(f"{name}.py", f"class Cart:\n    def total(self): return '{name}'\n")
    repo.write("box.py", "from first import Cart\nclass Box:\n    cart: Cart\n")
    repo.write("factory.py", "from box import Box\ndef make() -> Box: return Box()\n")
    repo.write("use.py", "from factory import make\ndef run(): return make().cart.total()\n")
    base = repo.commit("indirect receiver")
    repo.write("box.py", "from second import Cart\nclass Box:\n    cart: Cart\n")
    head = repo.commit("switch the cart provider")
    events = []
    with SnapshotBuilder(repo.path, tmp_path / "cache", events.append) as builder:
        before, after, _ = builder.pair(base, head)
    assert "use.py" in before.graph.files_typed_by({"box.py"})
    assert f"Review graph refreshed from {base[:12]} to {head[:12]}" in events
    targets = {e.target_id for e in after.graph.get_edges(EdgeType.CALLS, "use.py:run:Function")}
    assert "second.py:Cart.total:Method" in targets and "first.py:Cart.total:Method" not in targets
    assert _shape(after.graph) == _clean(repo, head)


def test_edit_preserves_enabled_language_scope_during_the_file_walk(git_repo):
    repo = git_repo()
    repo.write(".code-intel.toml", '[languages]\nenabled = ["python"]\n')
    repo.write("app.py", "def app(): return 1\n")
    repo.write("client.ts", "export const client = 1;\n")
    base = repo.commit("enable only Python")
    repo.write("app.py", "def app(): return 2\n")
    repo.write("agent.go", "package agent\nfunc Run() {}\n")
    head = repo.commit("edit Python and add a disabled language")
    events = []
    with SnapshotBuilder(repo.path, log=events.append) as builder:
        _, actual, _ = builder.pair(base, head)
    assert any(event.startswith("Review graph refreshed") for event in events)
    assert _shape(actual.graph) == _clean(repo, head)
