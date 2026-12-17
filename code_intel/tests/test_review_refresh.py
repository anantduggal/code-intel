"""Graph reuse must preserve review evidence, including multiplicity, order and the base."""

import json
import sys
from collections import Counter

import pytest

from code_intel.constants import EdgeType, NodeKind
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
    assert "use.py" in before.graph.files_reading({"box.py"})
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


def _name_reads(graph, path):
    node = next(n for n in graph.iter_nodes() if n.kind == NodeKind.FILE and n.file_path == path)
    return set((node.metadata or {}).get("name_reads") or ())


def _edit_reading(monkeypatch, repo, base, head):
    """The head edited from the base, and every file whose name reads the edit collected."""
    import pipeline.references as references

    events, read = [], []
    original = references._python_sources

    def recording(graph, root, changed):
        # only the files whose name reads are collected again: a scan that just looks for names is not a re-read
        collecting = sys._getframe(1).f_code.co_name == "collect_name_reads"
        for node, source in original(graph, root, changed):
            if collecting:
                read.append(node.file_path)
            yield node, source

    with SnapshotBuilder(repo.path, log=events.append) as builder:
        before = builder.at(base)
        monkeypatch.setattr(references, "_python_sources", recording)
        after = builder.at(head, seed=before)
    assert f"Review graph refreshed from {base[:12]} to {head[:12]}" in events
    return before.graph, after.graph, set(read)


# A read through an outside module (`torch.special`) is kept only for a registered name, and a read through a module is
# foreign until the repository has that top-level package; a root `__init__.py` makes no module foreign. Each shape
# flips the reads of an unchanged reader (`user.py`), so its stored facts go stale unless the edit re-reads it.
_LIB = "import torch\n\n\ndef plain():\n    return 1\n"
_LIB_REGISTERED = _LIB + '\n\n@torch.library.custom_op("ns::special", mutates_args=())\ndef special(x):\n    return x\n'
_LIB_SPECIAL = _LIB + "\n\ndef special(x):\n    return x\n"  # the same def, without its registering decorator
_TORCH_READER = "import torch\n\n\ndef use():\n    return torch.special(1)\n"
_PACKAGE_READER = "import newpkg\n\n\ndef use():\n    return newpkg.thing()\n"
_OUTSIDE_READER = "import requests\n\n\ndef use():\n    return requests.fetchit()\n"
_PACKAGE = "def thing():\n    return 1\n"
# (base files, head writes, head removals, the name whose read flips, read in the base, every file re-read)
_SHAPES = {
    "registered name added": ({"lib.py": _LIB, "user.py": _TORCH_READER}, {"lib.py": _LIB_REGISTERED}, (), "special", False, False),
    "registered name removed": ({"lib.py": _LIB_REGISTERED, "user.py": _TORCH_READER}, {"lib.py": _LIB}, (), "special", True, False),
    # the def stays and only its decorator comes or goes: no name changes, so only the narrowing can reach the reader
    "decorator added to a def": (
        {"lib.py": _LIB_SPECIAL, "user.py": _TORCH_READER},
        {"lib.py": _LIB_REGISTERED},
        (),
        "special",
        False,
        False,
    ),
    "decorator removed from a def": (
        {"lib.py": _LIB_REGISTERED, "user.py": _TORCH_READER},
        {"lib.py": _LIB_SPECIAL},
        (),
        "special",
        True,
        False,
    ),
    "package root added": ({"user.py": _PACKAGE_READER}, {"newpkg/__init__.py": _PACKAGE}, (), "thing", False, False),
    "package root removed": (
        {"user.py": _PACKAGE_READER, "newpkg/__init__.py": _PACKAGE},
        {},
        ("newpkg/__init__.py",),
        "thing",
        True,
        False,
    ),
    # the root turns into a package: no import names an outside module any more, so every reader through one changes
    "root becomes a package": ({"user.py": _OUTSIDE_READER}, {"__init__.py": ""}, (), "fetchit", False, True),
}


@pytest.mark.parametrize("shape", list(_SHAPES))
def test_changed_read_inputs_reread_only_files_that_name_them(git_repo, monkeypatch, shape):
    first, writes, removals, name, read_in_base, every = _SHAPES[shape]
    repo = git_repo()
    for path, text in first.items():
        repo.write(path, text)
    bystanders = {f"bystander{i}.py" for i in range(3)}
    for i in range(3):  # each reads through an outside module too, so a root package changes it as well
        repo.write(f"bystander{i}.py", f"import json\n\n\ndef other{i}():\n    return json.loads{i}('1')\n")
    base = repo.commit("a reader of a name")
    for path, text in writes.items():
        repo.write(path, text)
    for path in removals:
        repo.remove(path)
    head = repo.commit("the repository starts or stops providing it")
    before, after, read = _edit_reading(monkeypatch, repo, base, head)
    assert (name in _name_reads(before, "user.py")) is read_in_base
    assert (name in _name_reads(after, "user.py")) is not read_in_base
    assert _shape(after) == _clean(repo, head)
    assert "user.py" in read
    assert (read >= bystanders) if every else not (read & bystanders)


# `import app.utils` names no file: the import resolves by suffix, to the nearest `utils` module, and the two candidates
# are equally near. A full build lists files in path order; an edit re-adds the files it re-parses last, so the tie
# must not be broken by the order the graph holds its files in.
_TIED = {
    "app/__init__.py": "",
    "app/x/__init__.py": "",
    "app/y/__init__.py": "",
    "app/z/__init__.py": "",
    "app/x/utils.py": "def one():\n    return 1\n",
    "app/y/utils.py": "def two():\n    return 2\n",
    "app/z/m.py": "import app.utils\n\n\ndef f():\n    return app.utils.one()\n",
}
_TIE_SHAPES = {
    # the first candidate is re-parsed (and goes last in the graph), and so is its importer
    "a tied candidate and its importer edited": {
        "app/x/utils.py": _TIED["app/x/utils.py"] + "\n\ndef added():\n    return 3\n",
        "app/z/m.py": _TIED["app/z/m.py"] + "\n\ndef g():\n    return 4\n",
    },
    # a new candidate that comes first in path order
    "a tied candidate added": {"app/w/__init__.py": "", "app/w/utils.py": "def three():\n    return 3\n"},
}


@pytest.mark.parametrize("shape", list(_TIE_SHAPES))
def test_a_suffix_import_tie_resolves_as_in_a_full_build(git_repo, shape):
    repo = git_repo()
    for path, text in _TIED.items():
        repo.write(path, text)
    base = repo.commit("two equally near utils modules")
    for path, text in _TIE_SHAPES[shape].items():
        repo.write(path, text)
    head = repo.commit("one is edited or a third is added")
    with SnapshotBuilder(repo.path) as builder:
        after = builder.at(head, seed=builder.at(base))
    with SnapshotBuilder(repo.path) as builder:
        clean = builder.at(head).graph

    def target(graph):
        (edge,) = [e for e in graph.iter_edges() if e.type == EdgeType.IMPORTS and e.source_id.startswith("app/z/m.py:")]
        return edge.target_id.split(":")[0], edge.confidence

    assert target(clean)[1] == 0.5  # a suffix match among several candidates
    assert target(after.graph) == target(clean)
    assert _shape(after.graph) == _shape(clean)


def test_a_suffix_import_tie_keeps_a_full_builds_pick_when_a_module_has_two_files(git_repo):
    # `x.a` is both x/a.py and x/a/__init__.py; a full build walks it first at x/a.py, before x/a/Models/a.py, though
    # its file (the package) sorts after it. The tie must keep that walk order, in a full build and in an edit.
    repo = git_repo()
    files = {
        "x/__init__.py": "",
        "x/a.py": "",
        "x/a/__init__.py": "",
        "x/a/Models/a.py": "",
        "x/a/zz/imp.py": "import x.nope.a\n",
    }
    for path, text in files.items():
        repo.write(path, text)
    base = repo.commit("x.a and x.a.Models.a, equally near the importer")
    repo.write("x/a/Models/a.py", "def edited():\n    return 1\n")
    repo.write("x/a/zz/imp.py", files["x/a/zz/imp.py"] + "\n\ndef g():\n    return 2\n")
    head = repo.commit("the second candidate and the importer edited")
    with SnapshotBuilder(repo.path) as builder:
        after = builder.at(head, seed=builder.at(base))
    with SnapshotBuilder(repo.path) as builder:
        clean = builder.at(head).graph

    def target(graph):
        (edge,) = [e for e in graph.iter_edges() if e.type == EdgeType.IMPORTS and e.source_id.startswith("x/a/zz/imp.py:")]
        return edge.target_id.split(":")[0], edge.confidence

    assert target(clean) == ("x/a/__init__.py", 0.5)
    assert target(after.graph) == target(clean)


def test_the_head_edit_follows_a_module_that_binds_an_imported_name_elsewhere(git_repo):
    # c.py's import of n goes straight to n's definition, through api.py's own import: c.py has no edge into api.py,
    # so only the files its imports read (its import sources, kept from the base graph) send the edit back to it
    repo = git_repo()
    files = {
        "probe/__init__.py": "",
        "probe/sub.py": "def n():\n    return 1\n",
        "probe/other.py": "def n():\n    return 2\n",
        "probe/api.py": "from probe.sub import n\n",
        "probe/c.py": "from probe.api import n\n\n\ndef go():\n    return n()\n",
    }
    for path, text in files.items():
        repo.write(path, text)
    base = repo.commit("api re-exports sub's n")
    repo.write("probe/api.py", "from probe.other import n\n")
    head = repo.commit("api re-exports other's n")
    with SnapshotBuilder(repo.path) as builder:
        after = builder.at(head, seed=builder.at(base))
    calls = {e.target_id for e in after.graph.iter_edges() if e.type == EdgeType.CALLS and e.source_id == "probe/c.py:go:Function"}
    assert calls == {"probe/other.py:n:Function"}
    assert _shape(after.graph) == _clean(repo, head)
