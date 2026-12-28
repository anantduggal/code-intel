from pathlib import Path

from code_intel.advanced.tests_for import tests_for as select_tests_for
from code_intel.advanced.trace import trace
from code_intel.constants import SUBCLASS_HOOK, EdgeType
from code_intel.db import GraphStore
from code_intel.graph import places_of, sure_places
from code_intel.mcp.tools.impact_answer import format_impact_answer
from code_intel.tests.graph_fixture import build_graph, build_python_graph, call_pairs
from pipeline.invariants import check_invariants


def test_a_class_definition_calls_the_nearest_parent_hook(tmp_path: Path) -> None:
    files = {
        "lib.py": """\
class Origin:
    def __init_subclass__(cls, **kwargs): pass

class Middle(Origin):
    pass

class Interceptor(Middle):
    def __init_subclass__(cls, **kwargs): pass
""",
        "use.py": """\
import typing as t
from lib import Interceptor, Middle

class Child(Middle):
    pass

class Second(Middle):
    pass

class Outer:
    class Inner(Middle):
        pass

def make():
    return Child()

def make_outer():
    return Outer()

def run_build():
    return build()

def build():
    class Nested(Interceptor):
        pass
    return Nested

if t.TYPE_CHECKING:
    class TypeOnly(Middle):
        pass
""",
        "tests/test_create.py": """\
from use import make, run_build

def test_build():
    assert run_build() is not None

def test_make():
    assert make() is not None
""",
    }
    graph = build_python_graph(tmp_path / "repo", files)
    origin = "lib.py:Origin.__init_subclass__:Method"
    interceptor = "lib.py:Interceptor.__init_subclass__:Method"
    calls = call_pairs(graph)
    assert ("use.py:use.py:File", origin) in calls
    assert ("use.py:build:Function", interceptor) in calls
    assert ("use.py:build:Function", origin) not in calls
    sites = {
        line
        for edge in graph.get_edges(EdgeType.CALLS, "use.py:use.py:File")
        if edge.target_id == origin and edge.metadata.get("resolution_tier") == SUBCLASS_HOOK
        for line, _, confidence in sure_places(edge.confidence, places_of(edge.metadata))
        if confidence == 1.0
    }
    assert sites == {4, 7, 11}
    with GraphStore(tmp_path / "graph.db") as store:
        store.init_db()
        store.bulk_load(graph)
        assert not trace(store, "use.py:make:Function", origin).paths
        assert not trace(store, "use.py:make_outer:Function", origin).paths
        result = trace(store, "use.py:run_build:Function", interceptor)
        assert any(
            [hop.node.id for hop in path.hops] == ["use.py:run_build:Function", "use.py:build:Function", interceptor]
            for path in result.paths
        )
        assert "run_build" in format_impact_answer(interceptor, store)
        assert "tests/test_create.py::test_build" in {hit.node_id for hit in select_tests_for(store, interceptor).hits}


def test_a_shebang_identifies_a_python_script_with_a_subclass_hook(tmp_path: Path) -> None:
    script = """\
#!/usr/bin/env python3
class Origin:
    def __init_subclass__(cls, **kwargs): pass

class Child(Origin):
    pass
"""
    graph = build_python_graph(tmp_path, {"register-items": script})
    assert ("register-items:register-items:File", "register-items:Origin.__init_subclass__:Method") in call_pairs(graph)
    assert "calls_have_known_tier" not in {violation.check for violation in check_invariants(graph)}


def test_a_flask_class_handler_does_not_run_its_subclass_hook_during_a_request(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path,
        {
            "flask/__init__.py": "",
            "flask/views.py": """\
class MethodView:
    def __init_subclass__(cls, **kwargs): pass
""",
            "app.py": """\
from flask import Flask
from flask.views import MethodView

def answer():
    return "OK"

class RouteView(MethodView):
    def get(self):
        return answer()

app = Flask(__name__)
app.add_url_rule("/methodview", view_func=RouteView.as_view("methodview"))
""",
        },
    )
    hook = "flask/views.py:MethodView.__init_subclass__:Method"
    assert ("app.py:app.py:File", hook) in call_pairs(graph)
    steps = {
        edge.source_id
        for edge in graph.get_edges(edge_type=EdgeType.STEP_IN_PROCESS)
        if edge.target_id == "process:endpoint:GET:/methodview"
    }
    assert "app.py:RouteView.get:Method" in steps
    assert "app.py:answer:Function" in steps
    assert hook not in steps
