"""Impact follows the field that holds a callable and the ways it can run."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import MAY_RUN
from code_intel.db import GraphStore
from code_intel.mcp.hubs import load_hubs, save_hubs
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools.impact import batch_bfs_each, who_reaches
from code_intel.review.checks import Index
from code_intel.review.facts import test_facts as review_test_facts
from code_intel.review.sources import WORKTREE, Snapshot
from code_intel.tests.differential import INITIAL_FILES, Repo, run_replay
from code_intel.tests.graph_fixture import build_graph

SOURCE = """from dataclasses import dataclass, field

def get_status(self): return 200
def set_status(self, value): self.code = value
def contains(self, value): return True
def make_items(): return []
def default(): return 1
def visit(self): return 2
def parse(self): return 3
def hidden(self): return 4
def parse_form(self): return 6
def immediate(): return 5

class Response:
    status = property(get_status, set_status)
    eager = immediate()

    def __init__(self):
        self.status = 200

    def unrelated(self): return 0

class Form:
    handlers = {"form": parse_form, "other": parse_form}

    def parse(self):
        return self.handlers["form"](self)

def handle(): return Form().parse()
def never_parse(): return Form()
def parse_direct(f: Form): return parse_form(f)

class Box:
    __contains__ = contains

@dataclass
class Bag:
    items: list = field(default_factory=make_items)

class Engine:
    def default(): return 0
    default = staticmethod(default)

    def go(self):
        return self.default()

class Plugin(Engine):
    default = staticmethod(default)

class Visitor:
    visit_a = visit

    def go(self):
        return getattr(self, "visit_a")()

class Parser:
    _parse = parse

    def go(self):
        return self._parse()

class Unread:
    action = hidden

def read_status(r: Response): return r.status
def construct(): return Response()
def unknown(b): return b.status
def membership(): return 1 in Box()
def build_bag(): return Bag()
def read_items(b: Bag): return b.items
def read_contains(b: Box): return b.__contains__
def build_unread(): return Unread()
"""


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    root = tmp_path_factory.mktemp("class-field-impact")
    graph = build_graph(root, {"app.py": SOURCE})
    return root, graph


def _ask(root: Path, command: str, symbol: str) -> dict:
    reply = CliRunner().invoke(cli, [command, symbol, "--repo", str(root / "repo"), "--db", str(root / "out/graph.db"), "--json"])
    assert reply.exit_code == 0, reply.output
    return json.loads(reply.output)


def _affected(root: Path, symbol: str) -> dict:
    return {row["id"]: row for rows in _ask(root, "impact", symbol)["tiers"].values() for row in rows}


@pytest.fixture(scope="module")
def callable_field_tests(tmp_path_factory):
    root = tmp_path_factory.mktemp("callable-field-tests")
    files = {
        "readers.py": """
def from_rfc(text): return 'rfc:' + text
def tidy(text): return text.strip()
def base_clean(text): return text
def child_clean(text): return text.lstrip()

class DateTime:
    readers = {'rfc': from_rfc}

    def load(self, text, style):
        return self.readers[style](text)

class Text:
    clean = staticmethod(tidy)

    def load(self, text):
        return self.clean(text)

class Base:
    clean = staticmethod(base_clean)

    def load(self, text):
        return self.clean(text)

class Child(Base):
    clean = staticmethod(child_clean)

def read_inherited(reader: Base, text):
    return reader.load(text)
""",
        "tests/test_reading.py": """
from readers import Base, Child, DateTime, Text, read_inherited

def test_a_mail_date_is_read():
    assert DateTime().load('x', 'rfc') == 'rfc:x'

def test_a_text_is_cleaned():
    assert Text().load(' x ') == 'x'

def test_a_child_uses_its_cleaner():
    assert read_inherited(Child(), ' x') == 'x'

def test_the_base_keeps_whitespace():
    assert read_inherited(Base(), ' x') == ' x'
""",
    }
    graph = build_graph(root, files)
    return root, Index.of(Snapshot(WORKTREE, WORKTREE, root / "repo", graph, list(files)))


@pytest.mark.parametrize(
    ("name", "test", "may"),
    [
        ("from_rfc", "test_a_mail_date_is_read", False),
        ("tidy", "test_a_text_is_cleaned", False),
        ("child_clean", "test_a_child_uses_its_cleaner", True),
    ],
)
def test_callable_fields_reach_the_tests_that_run_them(callable_field_tests, name, test, may):
    root, index = callable_field_tests
    target = f"readers.py:{name}:Function"
    runner_id = f"tests/test_reading.py::{test}"
    selected = _ask(root, "tests-for", target)["tests"]
    assert [(hit["run_id"], hit["may"]) for hit in selected] == [(runner_id, may)]
    [fact] = review_test_facts(index, target)
    assert fact.id == f"test:{runner_id}"
    assert ("may reach it" in fact.fact) is may


def test_a_property_reaches_the_reader_and_the_constructor_that_sets_it(built):
    root, graph = built
    links = {(e.source_id, e.target_id) for e in graph.iter_edges() if e.type == "REFERENCES"}
    assert ("app.py:Response.status:Field", "app.py:get_status:Function") in links
    assert ("app.py:Response:Class", "app.py:get_status:Function") not in links
    get, set_ = (_affected(root, name) for name in ("app.py:get_status:Function", "app.py:set_status:Function"))
    assert "app.py:read_status:Function" in get
    assert "app.py:construct:Function" in set_
    assert "app.py:Response.unrelated:Method" not in get
    places = _ask(root, "impact", "app.py:get_status:Function")["lines_without_a_link"]
    assert any(
        path == "app.py" and line == SOURCE.splitlines().index("def unknown(b): return b.status") + 1 for path, line, *_ in places["status"]
    )
    named = _ask(root, "callers", "app.py:get_status:Function")["references"]
    assert any(
        row["id"] == "app.py:Response.status:Field"
        and [next(i for i, line in enumerate(SOURCE.splitlines(), 1) if "status = property" in line), 22] in row["called_at"]
        for row in named
    )


@pytest.mark.parametrize(
    ("symbol", "user"),
    [
        ("contains", "membership"),
        ("make_items", "build_bag"),
        ("hidden", "build_unread"),
    ],
)
def test_invisible_runtime_routes_keep_the_class_as_possible(built, symbol, user):
    root, graph = built
    target = f"app.py:{symbol}:Function"
    links = [e for e in graph.iter_edges() if e.type == "REFERENCES" and e.target_id == target]
    assert any(e.source_id.endswith(":Field") for e in links)
    assert any(e.source_id.endswith(":Class") and e.confidence <= MAY_RUN for e in links)
    assert _affected(root, target)[f"app.py:{user}:Function"]["possible"]


@pytest.mark.parametrize(
    ("symbol", "user"),
    [
        ("default", "Engine.go"),
        ("visit", "Visitor.go"),
        ("parse", "Parser.go"),
    ],
)
def test_fields_reach_base_readers_alias_calls_and_named_reads(built, symbol, user):
    root, _ = built
    assert f"app.py:{user}:Method" in _affected(root, f"app.py:{symbol}:Function")


def test_an_immediate_call_still_runs_at_class_creation(built):
    _, graph = built
    assert any(
        e.source_id == "app.py:Response:Class" and e.target_id == "app.py:immediate:Function" and e.type == "CALLS"
        for e in graph.iter_edges()
    )


def test_update_recomputes_the_class_route_when_the_only_reader_moves(tmp_path):
    lib = "def run(self): return 1\n\nclass Box:\n    run = run\n"
    use = "from lib import Box\n\ndef use(): return Box().run()\n"

    def read(repo: Repo) -> None:
        repo.write("use.py", use)

    def stop_reading(repo: Repo) -> None:
        repo.write("use.py", use.replace("Box().run()", "Box()"))

    steps = run_replay(
        tmp_path,
        [("add reader", read), ("remove reader", stop_reading), ("restore reader", read)],
        initial_files={**INITIAL_FILES, "lib.py": lib, "use.py": "from lib import Box\n"},
    )
    for step, fallback in zip(steps, (False, True, False), strict=True):
        assert step.incremental_path_taken
        assert step.diff.empty, step.diff.summary()
        assert step.strict == []
        assert step.db_diff == ""
        users = {
            edge.source_id
            for edge in step.incremental.iter_edges()
            if edge.type == "REFERENCES" and edge.target_id == "lib.py:run:Function"
        }
        assert ("lib.py:Box:Class" in users) is fallback
        assert "lib.py:Box.run:Field" in users


def test_a_mapping_keeps_callable_values_on_its_field(built):
    root, graph = built
    target = "app.py:parse_form:Function"
    assert any(e.source_id == "app.py:Form.handlers:Field" and e.target_id == target for e in graph.iter_edges())
    rows = _affected(root, target)
    assert "app.py:handle:Function" in rows
    assert "app.py:never_parse:Function" not in rows
    places = _ask(root, "callers", target)["references"]
    field = next(row for row in places if row["id"] == "app.py:Form.handlers:Field")
    assert len(field["called_at"]) == 2


def test_served_and_precomputed_impact_follow_the_same_field(built, tmp_path):
    root, graph = built
    target = "app.py:parse_form:Function"
    save_hubs(graph, tmp_path)
    hubs, _ = load_hubs(tmp_path)
    assert target in hubs
    db = GraphStore(root / "out/graph.db")
    db.init_db(read_only=True)
    with db:
        tiers = batch_bfs_each(db, [target])[target]
        users = {row["id"] for group in tiers.values() for row in group}
        assert "app.py:handle:Function" in users
        assert users == {row["id"] for group in hubs[target].values() for row in group}
        asked = "app.py:contains:Function"
        assert who_reaches(asked, ServingGraph(db)) == who_reaches(asked, db)


def test_the_last_class_binding_decides_between_fields_and_methods(tmp_path):
    source = """from typing import TYPE_CHECKING

def placeholder(self): return 1
def current(self): return 2

class Consumer:
    queues = placeholder

    def queues(self):
        return 3

class QueueProperty:
    queues = None

    @property
    def queues(self):
        return 4

class Wrapped:
    def status(self):
        return 5

    status = property(status)

class Typed:
    parse = placeholder
    if TYPE_CHECKING:
        parse = current
    else:
        def parse(self):
            return 6

class Chained:
    left = right = current

    def right(self):
        return 7

class Rebound:
    hook = placeholder
    hook = current

class Saved:
    ready = placeholder
    ready = staticmethod(ready)
    rows = {"a": placeholder}
    rows = dict(rows, b=current)

def read(consumer: Consumer, prop: QueueProperty, wrapped: Wrapped, rebound: Rebound):
    return consumer.queues(), prop.queues, wrapped.status, rebound.hook()
"""
    graph = build_graph(tmp_path, {"app.py": source})
    fields = {n.id: n.start_line for n in graph.iter_nodes() if n.kind == "Field"}
    assert "app.py:Consumer.queues:Field" not in fields
    assert "app.py:QueueProperty.queues:Field" not in fields
    assert sorted(fields) == [
        "app.py:Chained.left:Field",
        "app.py:Rebound.hook:Field",
        "app.py:Saved.ready:Field",
        "app.py:Saved.rows:Field",
        "app.py:Wrapped.status:Field",
    ]
    assert fields["app.py:Rebound.hook:Field"] == source.splitlines().index("    hook = placeholder") + 1
    refs = {(e.source_id, e.target_id) for e in graph.iter_edges() if e.type == "REFERENCES"}
    assert ("app.py:Chained.left:Field", "app.py:current:Function") in refs
    assert ("app.py:Rebound.hook:Field", "app.py:current:Function") in refs
    assert ("app.py:Rebound.hook:Field", "app.py:placeholder:Function") in refs
    assert ("app.py:Saved.ready:Field", "app.py:placeholder:Function") in refs
    assert ("app.py:Saved.rows:Field", "app.py:placeholder:Function") in refs
    assert ("app.py:Saved.rows:Field", "app.py:current:Function") in refs
    assert ("app.py:Wrapped.status:Field", "app.py:Wrapped.status:Method") in refs


def test_updating_the_class_binding_matches_a_full_build(tmp_path):
    field = "def handler(self): return 1\n\nclass Box:\n    handler = handler\n"
    method = field + "\n    def handler(self): return 2\n"

    def replace_field(repo: Repo) -> None:
        repo.write("lib.py", method)

    def restore_field(repo: Repo) -> None:
        repo.write("lib.py", field)

    steps = run_replay(
        tmp_path,
        [("define the method", replace_field), ("restore the field", restore_field)],
        initial_files={**INITIAL_FILES, "lib.py": field, "use.py": "from lib import Box\n\ndef use(box: Box): return box.handler()\n"},
    )
    for step, field_survives in zip(steps, (False, True), strict=True):
        assert step.incremental_path_taken
        assert step.diff.empty, step.diff.summary()
        assert step.strict == []
        assert step.db_diff == ""
        assert (step.incremental.get_node("lib.py:Box.handler:Field") is not None) is field_survives


def test_a_typing_only_declaration_remains_without_a_runtime_replacement(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "app.py": """from typing import TYPE_CHECKING

class Declarative:
    if TYPE_CHECKING:
        name: str

class Actual:
    if TYPE_CHECKING:
        name: str
    else:
        @property
        def name(self): return "actual"

def read(obj: Declarative): return obj.name
def get_property(obj: Actual): return obj.name
"""
        },
    )
    assert graph.get_node("app.py:Declarative.name:Field") is not None
    assert graph.get_node("app.py:Actual.name:Field") is None
    assert any(
        e.type == "READS" and e.source_id == "app.py:read:Function" and e.target_id == "app.py:Declarative.name:Field"
        for e in graph.iter_edges()
    )


def test_a_nested_class_keeps_the_existing_field_and_its_readers(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "lib.py": """from typing import TYPE_CHECKING

class Select:
    if TYPE_CHECKING:
        options: type
    else:
        class options:
            pass

    def from_self(self): return self.options

def from_instance(obj: Select): return obj.options
def from_class(): return Select.options
""",
            "app.py": "from lib import Select\n\ndef imported(): return Select.options\n",
        },
    )
    field = "lib.py:Select.options:Field"
    assert graph.get_node(field) is not None
    reads = {e.source_id for e in graph.iter_edges() if e.type == "READS" and e.target_id == field}
    assert {
        "lib.py:Select.from_self:Method",
        "lib.py:from_instance:Function",
        "lib.py:from_class:Function",
        "app.py:imported:Function",
    } <= reads
