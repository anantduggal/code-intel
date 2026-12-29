"""Looking up the fields of one changed type on the two sides of a diff."""

from collections import deque
from pathlib import Path
from weakref import ref

import pytest

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.review import heads, touched
from code_intel.review.checks import Index
from code_intel.review.class_fields import ChangedField
from code_intel.review.go_types_same import GoTypes
from code_intel.review.linemap import Diff
from code_intel.review.sources import Snapshot
from code_intel.review.ts_types import Sides
from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.review_fixture import git
from code_intel.tests.test_js_member_review import _USE, _report


def _side(root: Path, source: str) -> touched._File:
    root.mkdir()
    (root / "api.ts").write_text(source)
    return touched._File(Index(Snapshot(root.name, root.name, root, KnowledgeGraph())), "api.ts", set())


def _compare(tmp_path: Path, size: int) -> int:
    names = [f"x{i}" for i in range(size)]
    fields = tuple(ChangedField(name, "changed") for name in names)
    owner = Node(id="api.ts:Api:Interface", name="Api", kind=NodeKind.INTERFACE, file_path="api.ts", start_line=1, end_line=1)
    source = "interface Api {" + "".join(f"{name}: string;" for name in names) + "}"
    changed = source.replace("string", "number")
    repo = write_repo(tmp_path / "repo", {"api.ts": source})
    git(repo, "commit", "-qm", "old")
    (repo / "api.ts").write_text(changed)
    git(repo, "commit", "-qam", "new")
    diff = Diff("HEAD~1", "HEAD")
    was, now = _side(tmp_path / "old", source), _side(tmp_path / "new", changed)
    result = touched._fields_differ(was, owner, now, owner, Sides(repo, diff), GoTypes(repo, diff), fields)
    assert list(result) == names
    assert all(change.what for change in result.values())
    assert was.root is not None and now.root is not None
    return was.root.descendant_count + now.root.descendant_count


@pytest.mark.parametrize("size", [16, 32])
def test_one_walk_per_side(monkeypatch, tmp_path, size):
    visits = 0

    class Counted(deque):
        def popleft(self):
            nonlocal visits
            visits += 1
            return super().popleft()

    monkeypatch.setattr(heads, "deque", Counted)
    nodes = _compare(tmp_path, size)
    assert 0 < visits <= nodes


def test_interrupted_comparison_releases_both_queues(monkeypatch, tmp_path):
    queues = []

    class Tracked(deque):
        def __init__(self, items):
            super().__init__(items)
            queues.append(ref(self))

    def interrupt(*args, **kwargs):
        assert len(queues) == 2 and all(q() for q in queues)
        raise RuntimeError("interrupted")

    monkeypatch.setattr(heads, "deque", Tracked)
    monkeypatch.setattr(touched, "_compared", interrupt)
    with pytest.raises(RuntimeError, match="interrupted") as error:
        _compare(tmp_path, 16)
    assert error.traceback
    assert all(q() is None for q in queues)


def test_a_hit_does_not_skip_its_children(tmp_path):
    root = _side(tmp_path / "old", "const owner = {nested: {hit: 1}, hit: 2};").root
    assert root is not None
    fields = heads.FieldDeclarations()
    for name, expected in (("owner", b"owner = {nested: {hit: 1}, hit: 2}"), ("hit", b"hit: 2"), ("nested", b"nested: {hit: 1}")):
        found = heads._declaration(root, name, 1, 1, fields=fields)
        assert found == heads._declaration(root, name, 1, 1)
        assert found is not None and found.text == expected


def test_a_name_that_only_begins_here_waits_for_a_whole_match(tmp_path):
    root = _side(tmp_path / "old", "interface Api { Api: string;\n later: number;\n}").root
    assert root is not None
    fields = heads.FieldDeclarations()
    found = heads._declaration(root, "Api", 1, 1, fields=fields)
    assert found is not None and found.type == "property_signature"
    root = _side(tmp_path / "new", "interface Api { first: string;\n later: number;\n}").root
    assert root is not None
    fields = heads.FieldDeclarations()
    found = heads._declaration(root, "Api", 1, 1, fields=fields)
    assert found is not None and found.type == "interface_declaration"
    assert heads._declaration(root, "later", 1, 1, fields=fields) is None


def test_wide_class_keeps_the_installed_function(tmp_path, monkeypatch):
    searches = []
    compare = touched._fields_differ

    def counted(*args, **kwargs):
        class Queue(deque):
            def __init__(self, items):
                super().__init__(items)
                searches.append(1)

        with monkeypatch.context() as patch:
            patch.setattr(heads, "deque", Queue)
            return compare(*args, **kwargs)

    monkeypatch.setattr(touched, "_fields_differ", counted)
    fields = "".join(f"  x{i} = 1;\n" for i in range(16))
    before = "class Lib {\n" + fields + "}\nLib.run = (x) => x\nmodule.exports = Lib\n"
    after = before.replace("= 1;", '= "new";').replace("(x)", "(x, y)")
    _, report = _report(tmp_path, before, after, _USE)
    caller = next(row for row in report["outside_callers"] if row["name"] == "page")
    assert caller["tier"] == "may_not_fit"
    assert "it takes 2 arguments now, and this gives 1" in caller["why"]
    assert len(searches) == 2
