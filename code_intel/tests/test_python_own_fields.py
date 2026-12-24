"""Who reads and who sets a field of a Python class, by the call tracer's own rules: no type checker is asked."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from code_intel.constants import MAY_RUN, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph, places_of
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph
from code_intel.tests.test_python_fields import APP, MADE, MADE_APP, MADE_USES, USES
from code_intel.tests.test_python_fields import LIB as LIB_OF_THE_CHECKER

LIB = """from dataclasses import KW_ONLY, dataclass, field
from typing import ClassVar, NamedTuple

from pydantic import BaseModel


class Base:
    kind = "x"
    rate: int = 5

    def __init__(self):
        self.count = 0

    @property
    def size(self): return self._size

    @size.setter
    def size(self, value): self._size = value


class Till(Base):
    kind = "y"

    def add(self, n):
        self.count += n
        self.new = n
        self.size = n


@dataclass
class Row:
    a: int
    b: str = "b"


@dataclass
class More(Row):
    c: ClassVar[int] = 1
    d: int = field(init=False)
    _: KW_ONLY
    e: int = 0


class Point(NamedTuple):
    x: int
    y: int = 0


class Model(BaseModel):
    size: int


class Order:
    def __init__(self, total, note=None, *, tax=0):
        self.total = total
        self.note = note or "none"
        tax = round(tax)
        self.tax = tax


def make() -> Till: ...
"""
HEAD = (
    "from lib import Base, Model, More, Order, Point, Row, Till, make\n\n\ndef use(t: Till, r: Row, either: Till | Row, x, options):\n    "
)
#: What ``use`` does -> the fields it reads, and those it sets, to what: beside what ``test_python_fields.py`` lists for a checker.
OWN: dict[str, tuple[set[str], dict[str, str]]] = {
    "make().new = r.b": ({"Row.b"}, {"Till.new": "r.b"}),
    "Till.kind; Base.kind": ({"Till.kind", "Base.kind"}, {}),
    "x.count; x.a = 1": (set(), {}),
    "t.size = 1": (set(), {}),  # it runs the setter
    "More(7, 'x', e=8)": (set(), {"Row.a": "7", "Row.b": "'x'", "More.e": "8"}),
    "Model(size=5)": (set(), {"Model.size": "5"}),
    # a constructor that somebody wrote: what it keeps as it gets it
    "Order(4, 'n', tax=2)": (set(), {"Order.total": "4"}),
    "Order(total=4)": (set(), {"Order.total": "4"}),
    "Till(9)": (set(), {}),
}


def _links(graph: KnowledgeGraph, kind: EdgeType) -> dict[tuple[str, str], tuple[str, float]]:
    """(user, field) -> what it sets the field to, and how sure the link is."""
    return {
        (e.source_id, e.target_id.split(":")[1]): (" | ".join(text for _, text in e.metadata.get("values", ())), e.confidence)
        for e in graph.get_edges(edge_type=kind)
    }


def test_who_reads_and_who_sets(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path, {"lib.py": LIB, **{f"app{n}.py": HEAD + code + "\n" for n, code in enumerate(OWN)}}, dead_code=False
    )
    reads, writes = _links(graph, EdgeType.READS), _links(graph, EdgeType.WRITES)
    found = {
        code: (
            {field for user, field in reads if user.startswith(f"app{n}.py:")},
            {field: value for (user, field), (value, _) in writes.items() if user.startswith(f"app{n}.py:")},
        )
        for n, code in enumerate(OWN)
    }
    assert found == OWN
    assert {sure for (user, _), (_, sure) in [*reads.items(), *writes.items()] if user.startswith("app")} == {1.0}


#: Rows of the checker's list that our rules answer otherwise: a constant is read by REFERENCES, and a constructor that somebody wrote sets
#: what it keeps.
OTHERWISE = {
    "return LIMIT": set(),
    "Own(1)": {("WRITES", "Own.a", "1")},
}


def test_what_a_checker_says_our_rules_say_too(tmp_path: Path) -> None:
    rows = [(LIB_OF_THE_CHECKER, "lib.py", APP, body, links) for body, links in USES]
    rows += [
        (MADE, "made.py", MADE_APP, body, {("READS" if "case" in body else "WRITES", field, value) for field, value, _ in links})
        for body, links in MADE_USES
    ]
    files = {
        "lib.py": LIB_OF_THE_CHECKER,
        "made.py": MADE,
        **{f"app{n}.py": app.format(body=body) for n, (_, _, app, body, _) in enumerate(rows)},
    }
    graph = build_python_graph(tmp_path, files, dead_code=False)
    found: dict[str, set[tuple[str, str, str]]] = {f"app{n}.py": set() for n in range(len(rows))}
    for kind in (EdgeType.READS, EdgeType.WRITES):
        for (user, field), (value, _) in _links(graph, kind).items():
            found.setdefault(user.split(":")[0], set()).add((kind.value, field, value))
    assert {body: found[f"app{n}.py"] for n, (*_, body, _) in enumerate(rows)} == {
        body: OTHERWISE.get(body, links) for *_, body, links in rows
    }


def test_what_is_only_possible(tmp_path: Path) -> None:
    app = HEAD + "either.count\n    Row(*options)\n    Row(**options)\n"
    graph = build_python_graph(tmp_path, {"lib.py": LIB, "app.py": app}, dead_code=False)
    assert _links(graph, EdgeType.READS)["app.py:use:Function", "Base.count"][1] == MAY_RUN
    assert {_links(graph, EdgeType.WRITES)["app.py:use:Function", field][1] for field in ("Row.a", "Row.b")} == {MAY_RUN}


def test_the_symbols_and_the_methods_that_set_them(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, {"lib.py": LIB}, dead_code=False)
    fields = {n.id.split(":")[1]: n.metadata for n in graph.iter_nodes() if n.kind == NodeKind.FIELD}
    assert fields["Base.rate"] == {"owner": "lib.py:Base:Class", "type": "int", "default": "5"}
    assert {"Base.count", "Base._size", "Till.kind", "Till.new"} < fields.keys()
    assert not {"Till.count", "Base.size", "Till.size"} & fields.keys()  # one of the class above, and a property
    writes = {(user.split(":")[1], field) for user, field in _links(graph, EdgeType.WRITES)}
    assert {
        ("Base.__init__", "Base.count"),
        ("Till.add", "Base.count"),
        ("Base.size", "Base._size"),
        ("Order.__init__", "Order.total"),
    } < writes


def _write(files: dict[str, str]) -> Callable[[Repo], None]:
    def write(repo: Repo) -> None:
        for path, text in files.items():
            repo.write(path, text)

    return write


def test_an_update_gives_what_a_full_build_does(tmp_path: Path) -> None:
    app = "from lib import Till\n\n\ndef use(t: Till):\n    t.count = 4\n    return t.later\n"
    sub = "from lib import Till\n\n\nclass Sub(Till):\n    def f(self):\n        self.count = 1\n        self.mine = 2\n"
    wide = "from dataclasses import dataclass\n\nfrom lib import Row\n\n\n@dataclass\nclass Wide(Row):\n    z: int = 0\n"
    built = "from wide import Wide\n\n\ndef build(x):\n    Wide(1, 'b')\n    match x:\n        case Wide(first): return first\n"
    others = {f"other{n}.py": f"def f{n}(): ...\n" for n in range(6)}  # an update of few files is no full build
    others |= {"wide.py": wide, "built.py": built}
    steps = {
        "a reader": _write({"app.py": app.replace("4", "5")}),
        "a field by a name that none had": _write(
            {"lib.py": LIB.replace("        self.new = n\n", "        self.new = n\n        self.later = n\n")}
        ),
        "it goes again": _write({"lib.py": LIB}),
        "the base loses a field": _write(
            {"lib.py": LIB.replace("        self.count = 0\n", "        pass\n").replace("        self.count += n\n", "")}
        ),
        "and has it again": _write({"lib.py": LIB}),
        "another default": _write({"lib.py": LIB.replace("rate: int = 5", "rate: float = 6")}),
        "a dataclass above has its fields in another order": _write(
            {"lib.py": LIB.replace('    a: int\n    b: str = "b"\n', "    b: str\n    a: int = 0\n")}
        ),
        "the subclass goes": lambda repo: (repo.path / "sub.py").unlink(),
    }
    for step in run_replay(tmp_path, list(steps.items()), initial_files={"lib.py": LIB, "app.py": app, "sub.py": sub, **others}):
        assert step.incremental_path_taken, step.name
        assert _all(step.incremental) == _all(step.full), step.name
        assert ("app.py:use:Function", "Till.later") in _links(step.full, EdgeType.READS) or step.name != "a field by a name that none had"
        first = "Row.b" if step.name in ("a dataclass above has its fields in another order", "the subclass goes") else "Row.a"
        assert _links(step.full, EdgeType.WRITES)["built.py:build:Function", first][0] == "1"


def _all(graph: KnowledgeGraph) -> set[str]:
    kinds = (EdgeType.READS, EdgeType.WRITES)
    links = {
        repr((e.source_id, e.target_id, e.type.value, e.confidence, e.metadata)) for kind in kinds for e in graph.get_edges(edge_type=kind)
    }
    return links | {repr((n.id, n.start_line, n.source, n.metadata)) for n in graph.iter_nodes() if n.kind == NodeKind.FIELD}


#: The body of ``def __init__(self, total, other=0)`` -> the fields that ``Kept(4)`` sets to 4.
KEEPS = {
    "self.total = total": {"total"},
    "self.total = total\n        self.first = total": {"total", "first"},
    "self.total: int = total": {"total"},
    "if total < 0:\n            total = 0\n        self.total = total": set(),
    "total += 1\n        self.total = total": set(),
    "for total in other: pass\n        self.total = total": set(),
    "try:\n            total = int(total)\n        except ValueError: raise\n        self.total = total": set(),
    "self.total = total\n        self.total = other": set(),
    "self.total = other\n        self.total = total": {"total"},
    "self.total = total\n        if other:\n            self.total = 0": set(),
    "if other:\n            self.total = total": set(),
    "self.total = total\n        total = 0": {"total"},
}


def test_what_a_constructor_keeps_as_it_gets_it(tmp_path: Path) -> None:
    files = {
        f"app{n}.py": f"class Kept:\n    def __init__(self, total, other=0):\n        {body}\n\n\ndef use():\n    Kept(4)\n"
        for n, body in enumerate(KEEPS)
    }
    writes = _links(build_python_graph(tmp_path, files, dead_code=False), EdgeType.WRITES)
    found = {body: {field.partition(".")[2] for user, field in writes if user == f"app{n}.py:use:Function"} for n, body in enumerate(KEEPS)}
    assert found == KEEPS


PLACES = """from lib import Row, Till


def use(t: Till, r: Row):
    print("Größe", t.new, t.new, r.b)
    t.count += r.a
    (
        t
        .rate
    ) = 3
    del t.new
    held = t.new
    held()
    match r:
        case Row(1, b="Größe"):
            return Row(4, b=r.b)


class Less(Till):
    ä, kind = 1, "z"
"""


def test_a_link_says_where_the_name_of_the_field_stands(tmp_path: Path) -> None:
    """The column is that of the word itself, in characters. What gets in by its position has the line alone, and so has a call by another name."""
    graph = build_python_graph(tmp_path, {"lib.py": LIB, "app.py": PLACES}, dead_code=False)
    found = {
        (e.type.value, e.target_id.split(":")[1]): places_of(e.metadata)
        for kind in (EdgeType.READS, EdgeType.WRITES)
        for e in graph.get_edges(edge_type=kind)
        if e.source_id.startswith("app.py:")
    }
    assert found == {
        ("READS", "Till.new"): [[5, 21], [5, 28], [12, 13], [13]],
        ("READS", "Row.b"): [[5, 35], [15, 20], [16, 30]],
        ("READS", "Base.count"): [[6, 6]],
        ("WRITES", "Base.count"): [[6, 6]],
        ("READS", "Row.a"): [[6, 17], [15]],
        ("WRITES", "Base.rate"): [[9, 9]],
        ("WRITES", "Till.new"): [[11, 10]],
        ("WRITES", "Row.a"): [[16]],
        ("WRITES", "Row.b"): [[16, 26]],
        ("WRITES", "Till.kind"): [[20, 7]],
    }


def names_at_their_places(graph: KnowledgeGraph, files: dict[str, str]) -> int:
    """Checks that each place of a link to a field that has a column has the name of the field there; returns how many there are."""
    seen = 0
    for kind in (EdgeType.READS, EdgeType.WRITES):
        for e in graph.get_edges(edge_type=kind):
            for line, *column in places_of(e.metadata):
                if column:
                    name = e.target_id.split(":")[1].rpartition(".")[2]
                    assert files[e.source_id.split(":")[0]].splitlines()[line - 1][column[0] :].startswith(name), (
                        e.source_id,
                        name,
                        line,
                        column,
                    )
                    seen += 1
    return seen


def test_each_place_has_the_name_of_its_field(tmp_path: Path) -> None:
    programs = {f"app{n}.py": HEAD + code + "\n" for n, code in enumerate(OWN)} | {"app.py": PLACES}
    programs |= {f"checked{n}.py": APP.format(body=body) for n, (body, _) in enumerate(USES)}
    for lib in (LIB, LIB_OF_THE_CHECKER):
        files = {"lib.py": lib, **programs}
        assert names_at_their_places(build_python_graph(tmp_path / str(len(lib)), files, dead_code=False), files) > 20


BOTH_APP = """import lib
from lib import Row, total
from lib import total as other


def use(row: Row):
    row.total, lib.total = total, row.total + other
"""


def test_a_variable_and_a_field_of_one_name_each_have_their_own_places(tmp_path: Path) -> None:
    """All on one line: ``total`` at the top of a file, and ``Row.total``."""
    files = {"lib.py": "total = 1\n\n\nclass Row:\n    total: int = 0\n", "app.py": BOTH_APP}
    graph = build_python_graph(tmp_path, files, dead_code=False)
    found = {
        (e.type.value, e.target_id.split(":", 1)[1]): places_of(e.metadata)
        for kind in (EdgeType.READS, EdgeType.WRITES)
        for e in graph.get_edges(edge_type=kind)
        if e.source_id == "app.py:use:Function"
    }
    assert found == {
        ("READS", "Row.total:Field"): [[7, 38]],
        ("WRITES", "Row.total:Field"): [[7, 8]],
        ("READS", "total:Variable"): [[7, 27], [7, 46]],
        ("WRITES", "total:Variable"): [[7, 19]],
    }
