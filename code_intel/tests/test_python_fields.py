"""Python's fields: their symbols, and which function reads and which sets them, to what."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from code_intel.constants import MAY_RUN, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph
from pipeline.checker import native_program
from pipeline.languages.python_checker import ask_project
from pipeline.py_fields import add_fields

pytestmark = pytest.mark.skipif(native_program("python") is None, reason="pyrefly is not installed")

LIB = """from dataclasses import dataclass


class Base:
    kind = "x"
    rate: int = 5

    def __init__(self):
        self.count = 0


class Till(Base):
    kind = "y"

    def add(self, n):
        self.count += n
        self.new = n
        return self.rate


@dataclass
class Row:
    a: int
    b: str = "b"
"""
APP = "from lib import Row, Till\n\nLIMIT = 3\n\n\ndef use(t: Till, r: Row, x):\n    {body}\n"


def _graph(root: Path, files: dict[str, str]) -> KnowledgeGraph:
    """As the checker says it: without what the build's own rules said (``test_python_own_fields.py``)."""
    graph = build_python_graph(root, files, dead_code=False)
    graph.remove_edges([e for kind in (EdgeType.READS, EdgeType.WRITES) for e in graph.get_edges(edge_type=kind)])
    answers = ask_project(graph, root)
    assert answers is not None
    add_fields(graph, root, answers, answers.digests)
    return graph


def _links(graph: KnowledgeGraph, source: str) -> set[tuple[str, str, str]]:
    """Of ``app.py:use``: the kind of each link, the field, and what is set."""
    kinds = (EdgeType.READS, EdgeType.WRITES, EdgeType.REFERENCES)
    found = [
        e
        for kind in kinds
        for e in graph.get_edges(edge_type=kind)
        if e.source_id.rsplit(":", 1)[0] == source and e.metadata.get("language")
    ]
    return {(e.type.value, e.target_id.split(":")[1], " | ".join(text for _, text in e.metadata.get("values", ()))) for e in found}


def test_the_symbols(tmp_path):
    graph = _graph(tmp_path / "repo", {"lib.py": LIB})
    fields = {n.id: (n.start_line, n.source, n.metadata) for n in graph.iter_nodes() if n.kind == NodeKind.FIELD}
    base, till, row = ("lib.py:Base:Class", "lib.py:Till:Class", "lib.py:Row:Class")
    assert fields == {
        "lib.py:Base.kind:Field": (5, 'kind = "x"', {"owner": base, "default": '"x"'}),
        "lib.py:Base.rate:Field": (6, "rate: int = 5", {"owner": base, "type": "int", "default": "5"}),
        "lib.py:Base.count:Field": (9, "self.count = 0", {"owner": base, "default": "0"}),
        "lib.py:Till.kind:Field": (13, 'kind = "y"', {"owner": till, "default": '"y"'}),
        "lib.py:Till.new:Field": (17, "self.new = n", {"owner": till, "default": "n"}),
        "lib.py:Row.a:Field": (23, "a: int", {"owner": row, "type": "int"}),
        "lib.py:Row.b:Field": (24, 'b: str = "b"', {"owner": row, "type": "str", "default": '"b"'}),
    }


USES = [
    ("t.count = 4", {("WRITES", "Base.count", "4")}),
    ("t.count += x", {("READS", "Base.count", ""), ("WRITES", "Base.count", "+= x")}),
    ("t.count: int = 4", {("WRITES", "Base.count", "4")}),
    ("print(t.count, t.kind)", {("READS", "Base.count", ""), ("READS", "Till.kind", "")}),
    ("x, t.new = 1, 2", {("WRITES", "Till.new", "1, 2")}),
    ("for t.new in x: pass", {("WRITES", "Till.new", "x")}),
    ("with x as t.new: pass", {("WRITES", "Till.new", "x")}),
    ("del t.new", {("WRITES", "Till.new", "del")}),
    ("del t.new, r.b", {("WRITES", "Till.new", "del"), ("WRITES", "Row.b", "del")}),
    ("del (t.new, [r.b])", {("WRITES", "Till.new", "del"), ("WRITES", "Row.b", "del")}),
    ("del (t.new)", {("WRITES", "Till.new", "del")}),
    ("del t.new[0], r.b", {("READS", "Till.new", ""), ("WRITES", "Row.b", "del")}),
    ("t.new[0] = 1", {("READS", "Till.new", "")}),
    ("t.count = 1\n    t.count = 2", {("WRITES", "Base.count", "1 | 2")}),
    ('Row(1, b="c")', {("WRITES", "Row.a", "1"), ("WRITES", "Row.b", '"c"')}),
    ("t.count = 'a  b' + f( x )", {("WRITES", "Base.count", "'a  b' + f( x )")}),
    ("t.count = (\n        'a  b'\n        'c'\n    )", {("WRITES", "Base.count", "( 'a  b' 'c' )")}),
    ('t.count = """a\n  b"""', {("WRITES", "Base.count", '"""a\n  b"""')}),
    ("return lambda: r.b", {("READS", "Row.b", "")}),
    ("return LIMIT", {("REFERENCES", "LIMIT", "")}),
    ("return x.count", set()),  # nothing says what x is
    ("return t.add", set()),
]


@pytest.fixture(scope="module")
def uses(tmp_path_factory) -> KnowledgeGraph:
    """One build for all of `USES`, each in a file of its own."""
    files = {f"app{n}.py": APP.format(body=body) for n, (body, _) in enumerate(USES)}
    return _graph(tmp_path_factory.mktemp("uses") / "repo", {"lib.py": LIB, **files})


@pytest.mark.parametrize("n", range(len(USES)), ids=[body for body, _ in USES])
def test_who_reads_and_who_sets(uses, n):
    assert _links(uses, f"app{n}.py:use") == USES[n][1]


MADE = """from dataclasses import KW_ONLY, dataclass, field
from typing import NamedTuple


@dataclass
class Top:
    a: int


@dataclass
class Row(Top):
    b: str = "b"
    made: int = field(init=False, default=0)
    _: KW_ONLY
    late: int = 2


class Sub(Row): ...


class Pair(NamedTuple):
    left: int
    right: int = 0


class Outer:
    @dataclass
    class Row:
        inner: int


@dataclass
class Own:
    a: int

    def __init__(self, other):
        self.a = other


@dataclass
class Turned:
    total: int
    count: int
    __match_args__ = ("count", "total")


@dataclass
class Below(Turned):
    more: int = 0


class Heir(Turned): ...


class Plain:
    __match_args__ = ("one", "two")

    def __init__(self, one, two):
        self.one = one
        self.two = two


@dataclass
class Worked:
    one: int
    two: int
    __match_args__ = tuple(reversed(["one", "two"]))
"""


MADE_USES = [
    ('Row(1, "c", late=3)', {("Top.a", "1", 1.0), ("Row.b", '"c"', 1.0), ("Row.late", "3", 1.0)}),
    ("Sub(1)", {("Top.a", "1", 1.0)}),  # it has the constructor of the class above
    ("Pair(1, 2)", {("Pair.left", "1", 1.0), ("Pair.right", "2", 1.0)}),
    ("Outer.Row(1)", {("Outer.Row.inner", "1", 1.0)}),
    ("k(1)", {("Top.a", "1", 1.0)}),
    ("Own(1)", set()),  # its own constructor sets the field
    ("Row(*x)", {("Top.a", "*x", MAY_RUN), ("Row.b", "*x", MAY_RUN)}),
    ("Row(1, *x)", {("Top.a", "1", 1.0), ("Row.b", "*x", MAY_RUN)}),
    ("Row(1, late=2, **x)", {("Top.a", "1", 1.0), ("Row.b", "**x", MAY_RUN), ("Row.late", "2", 1.0)}),
    ("Top(n for n in x)", {("Top.a", "(n for n in x)", 1.0)}),
    ("match x:\n        case Row(1, late=n): pass", {("Top.a", "", 1.0), ("Row.late", "", 1.0)}),
    ("match x:\n        case Outer.Row(n): pass", {("Outer.Row.inner", "", 1.0)}),
    ("match x:\n        case Pair(_, n): pass", {("Pair.left", "", 1.0), ("Pair.right", "", 1.0)}),
    ("match x:\n        case Own(a=n): pass", {("Own.a", "", 1.0)}),
    ("match x:\n        case Turned(n): pass", {("Turned.count", "", 1.0)}),
    ("match x:\n        case Turned(n, total=m): pass", {("Turned.count", "", 1.0), ("Turned.total", "", 1.0)}),
    ("Turned(1, 2)", {("Turned.total", "1", 1.0), ("Turned.count", "2", 1.0)}),
    ("match x:\n        case Below(n): pass", {("Turned.total", "", 1.0)}),  # a dataclass gets its own again
    ("match x:\n        case Heir(n): pass", {("Turned.count", "", 1.0)}),
    ("match x:\n        case Plain(_, n): pass", {("Plain.one", "", 1.0), ("Plain.two", "", 1.0)}),
    ("match x:\n        case Worked(n): pass", set()),  # which field, only the running program knows
]
MADE_APP = (
    "from made import Below, Heir, Outer, Own, Pair, Plain, Row, Sub, Top, Turned, Worked\n\n\ndef use(x, k: type[Top]):\n    {body}\n"
)


@pytest.fixture(scope="module")
def made(tmp_path_factory) -> KnowledgeGraph:
    files = {f"app{n}.py": MADE_APP.format(body=body) for n, (body, _) in enumerate(MADE_USES)}
    return _graph(tmp_path_factory.mktemp("made") / "repo", {"made.py": MADE, **files})


@pytest.mark.parametrize("n", range(len(MADE_USES)), ids=[body for body, _ in MADE_USES])
def test_what_a_constructor_that_python_makes_sets_and_what_a_pattern_reads(made, n):
    body, links = MADE_USES[n]
    found = {
        (e.target_id.split(":")[1], " | ".join(text for _, text in e.metadata.get("values", ())), e.confidence)
        for e in made.get_edges(edge_type=EdgeType.READS if "case" in body else EdgeType.WRITES)
        if e.source_id == f"app{n}.py:use:Function"
    }
    assert found == links


TWO = """class Cart:
    def __init__(self):
        self.count = 1


class Big(Cart): ...


class Box:
    count: int = 2


class Keep:
    def __init__(self, c):
        self.it = Big() if c else Box()

    def go(self):
        return self.it.count


def pick(c) -> Cart | Box: ...


def sets(x: Cart | Box):
    x.count = 3


def one(x: Cart | Box):
    if isinstance(x, Box):
        return x.count


def nothing(x: Cart | None, y: "Cart | int"):
    return x.count


def called(c):
    return pick(c).count


def listed(xs: list[Cart | Box]):
    return "é", xs[0].count


def with_another(y: Cart | int):
    return y.count
"""


def test_a_value_that_can_be_of_several_classes_reads_the_field_of_each(tmp_path):
    graph = _graph(tmp_path / "repo", {"two.py": TWO})
    found: dict[str, dict[str, float]] = {}
    for kind in (EdgeType.READS, EdgeType.WRITES):
        for e in graph.get_edges(edge_type=kind):
            found.setdefault(f"{e.source_id.split(':')[1]} {kind.value}", {})[e.target_id.split(":")[1]] = e.confidence
    each = {"Cart.count": MAY_RUN, "Box.count": MAY_RUN}
    assert found == {
        "Cart.__init__ WRITES": {"Cart.count": 1.0},
        "Keep.__init__ WRITES": {"Keep.it": 1.0},
        "Keep.go READS": {"Keep.it": 1.0, **each},
        "sets WRITES": each,
        "one READS": {"Box.count": 1.0},
        "nothing READS": {"Cart.count": 1.0},
        "called READS": each,
        "listed READS": each,
        "with_another READS": {"Cart.count": MAY_RUN},
    }


LOCAL = """from dataclasses import dataclass


def make(n):
    @dataclass
    class Row:
        a: int
        b: str = "b"

    class Till:
        def __init__(self):
            self.count = 0

        def add(self):
            self.count += n

    row = Row(1)
    till = Till()
    till.count = 5
    return row.a, till.count


def other():
    class Row:
        a = 2

    return Row().a


class Row:
    a: int = 3


def third(row: Row):
    return row.a


def fourth(value):
    @dataclass
    class Pair:
        left: int

    match value:
        case Pair(x):
            return x
"""


def test_a_class_in_a_function_has_its_fields_too(tmp_path):
    """Three classes ``Row`` in one file, each with its own ``a``."""
    graph = _graph(tmp_path / "repo", {"local.py": LOCAL})
    fields = {
        (n.qualified_name or "").removeprefix("local:"): (n.start_line, n.metadata) for n in graph.iter_nodes() if n.kind == NodeKind.FIELD
    }
    assert {name: line for name, (line, _) in fields.items()} == {
        "make.Row.a": 7, "make.Row.b": 8, "make.Till.count": 12, "other.Row.a": 25, "Row.a": 31, "fourth.Pair.left": 41,
    }  # fmt: skip
    assert fields["make.Row.b"][1] == {"owner": "local.py:make.Row:Class", "type": "str", "default": '"b"'}
    assert _links(graph, "local.py:make") == {
        ("WRITES", "make.Row.a", "1"),
        ("WRITES", "make.Till.count", "5"),
        ("READS", "make.Row.a", ""),
        ("READS", "make.Till.count", ""),
    }
    assert _links(graph, "local.py:make.Till.add") == {("READS", "make.Till.count", ""), ("WRITES", "make.Till.count", "+= n")}
    assert _links(graph, "local.py:other") == {("READS", "other.Row.a", "")}
    assert _links(graph, "local.py:third") == {("READS", "Row.a", "")}
    assert _links(graph, "local.py:fourth") == {("READS", "fourth.Pair.left", "")}


def test_a_subclass_that_sets_a_field_of_its_base(tmp_path):
    graph = _graph(tmp_path / "repo", {"lib.py": LIB})
    assert _links(graph, "lib.py:Till.add") == {
        ("READS", "Base.count", ""),
        ("WRITES", "Base.count", "+= n"),
        ("WRITES", "Till.new", "n"),
        ("READS", "Base.rate", ""),
    }
    assert _links(graph, "lib.py:Till.kind") == {("WRITES", "Base.kind", '"y"')}  # it declares it anew


def _write(files: dict[str, str]) -> Callable[[Repo], None]:
    def write(repo: Repo) -> None:
        for path, text in files.items():
            repo.write(path, text)

    return write


def test_an_update_gives_what_a_full_build_does(tmp_path, monkeypatch):
    monkeypatch.setenv("CODE_INTEL_CHECKER", "1")
    app = APP.format(body="t.count = 4\n    Row(7)\n    return t.new")
    others = {f"other{n}.py": f"def f{n}(): ...\n" for n in range(6)}  # an update of few files is no full build
    steps = {
        "a reader": _write({"app.py": app.replace("4", "5")}),
        "the base loses the field": _write({"lib.py": LIB.replace("        self.count = 0\n", "        pass\n")}),
        "and has it again": _write({"lib.py": LIB}),
        "another default": _write({"lib.py": LIB.replace("rate: int = 5", "rate: float = 6")}),
        "the fields in another order": _write(
            {"lib.py": LIB.replace('    a: int\n    b: str = "b"\n', '    b: str = "b"\n    a: int = 0\n')}
        ),
        "a pattern reads them in an order of its own": _write(
            {"lib.py": LIB + '    __match_args__ = ("b", "a")\n', "app.py": APP.format(body="match r:\n        case Row(n): return n")}
        ),
        "and in another": _write({"lib.py": LIB + '    __match_args__ = ("a", "b")\n'}),
        "the subclass in a file of its own": _write(
            {"sub.py": "from lib import Till\n\n\nclass Sub(Till):\n    def f(self):\n        self.count = 1\n        self.mine = 2\n"}
        ),
        "and its base loses it": _write(
            {"lib.py": LIB.replace("        self.count = 0\n", "        pass\n").replace("        self.count += n\n", "")}
        ),
    }
    for step in run_replay(tmp_path, list(steps.items()), initial_files={"lib.py": LIB, "app.py": app, **others}):
        assert step.incremental_path_taken, step.name
        assert _all(step.incremental) == _all(step.full), step.name


def test_without_a_checker_the_symbols_are_those_of_a_build_that_asks_none(tmp_path, monkeypatch):
    text = "small = 1\nLIMIT = 2\n\n\ndef f():\n    return small\n"
    plain = build_python_graph(tmp_path / "plain", {"app.py": text}, dead_code=False)
    monkeypatch.setenv("CODE_INTEL_CHECKER", "1")
    monkeypatch.setattr("pipeline.checker.native_program", lambda language: None)
    wanted = build_python_graph(tmp_path / "wanted", {"app.py": text}, dead_code=False)
    assert {n.id for n in wanted.iter_nodes()} == {n.id for n in plain.iter_nodes()}


def _all(graph: KnowledgeGraph) -> set[str]:
    kinds = (EdgeType.READS, EdgeType.WRITES)
    links = {
        repr((e.source_id, e.target_id, e.type.value, e.confidence, e.metadata)) for kind in kinds for e in graph.get_edges(edge_type=kind)
    }
    return links | {repr((n.id, n.start_line, n.source, n.metadata)) for n in graph.iter_nodes() if n.kind == NodeKind.FIELD}
