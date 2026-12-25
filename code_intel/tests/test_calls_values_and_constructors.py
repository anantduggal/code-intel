"""A function used as a value, and a constructor call: two ways code reaches a function without naming it in a call.

A function passed, stored or assigned (``Thread(target=job)``, ``pool.submit(job)``, ``HANDLERS = {"GET": get}``,
``register(callback=on_done)``, ``TOOLS = [search]``, ``Thread(target=self.work)``) gets a ``REFERENCES`` edge from
the scope that uses it, at the line it is used. It is its own edge kind, apart from ``CALLS``: the function is not
called there, and a reader decides what to make of it. Only names bound the way a call to them would be (the file's
own defs, imports, ``self``'s class) count, never a fuzzy match on the name alone; a parameter or a local of the same
name is not the function. A property read (``self.size``) runs its getter: it is not a value.

A constructor call ``Worker(3)`` reaches the class, as before; the class, called, reaches what makes the object, ``__new__``,
``__init__`` and a dataclass's ``__post_init__``, its own or the nearest base's, as ``CALLS`` edges of the ``constructor_init``
tier. The caller's own calls are unchanged, and a walk along ``CALLS`` goes on through the class into these.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import FrameType
from typing import Any

from code_intel.constants import CONSTRUCTOR_INIT, EdgeType
from code_intel.tests.differential import run_replay
from code_intel.tests.graph_fixture import build_python_graph
from pipeline.invariants import check_invariants

JOBS = """class Base:
    def __init__(self, n):
        self.n = n


class Worker(Base):
    def work(self):
        return self.n


class Plain:
    def go(self):
        return 1


class Own(Base):
    def __init__(self):
        super().__init__(0)


def nightly(x=None):
    return x


def search(q):
    return q


def fetch(url):
    return url
"""

APP = """import threading
from concurrent.futures import ProcessPoolExecutor

from shop.jobs import Own, Plain, Worker, fetch, nightly, search

LIMIT = 3


def handle_get(req):
    return 1


def on_done(result):
    return result


HANDLERS = {"GET": handle_get}
TOOLS = [search, fetch]


def run():
    t = threading.Thread(target=nightly)
    with ProcessPoolExecutor() as pool:
        pool.submit(nightly, LIMIT)
    register(callback=on_done)
    Worker(3)
    Plain()
    Own()
    return t


def calls_only():
    return nightly()


def shadowed(nightly):
    return threading.Thread(target=nightly)


def unbound():
    return threading.Thread(target=helper_elsewhere)


def register(callback):
    return callback


class Service:
    def start(self):
        return threading.Thread(target=self.loop)

    def loop(self):
        return 1
"""
OTHER = "def helper_elsewhere():\n    return 1\n"
LAMBDAS = """import threading


def job():
    return 1


def wrap():
    run = lambda job: threading.Thread(target=job)
    call = lambda job: job()
    return run, call


def keep():
    return threading.Thread(target=job)
"""
SCOPES = """import threading


def job():
    return 0


def helper():
    return 0


def by_param(job):
    return threading.Thread(target=job)


def by_enclosing_param(job):
    def inner():
        return threading.Thread(target=job)

    return inner


def owner():
    def helper():
        return 1

    return helper


def user():
    return threading.Thread(target=helper)


def own():
    def helper():
        return 2

    return threading.Thread(target=helper)
"""
LONE = """import threading


def owner():
    def helper():
        return 1

    return helper


def user():
    return threading.Thread(target=helper)
"""
PROPS = """from functools import cached_property


class Box:
    @property
    def size(self):
        return 1

    @cached_property
    def name(self):
        return "b"

    def handler(self):
        return 2

    def report(self):
        return [self.size, self.name, self.handler]
"""

APP_ID, JOBS_ID = "shop/app.py", "shop/jobs.py"


def _graph(tmp_path: Path):
    files = {"shop/__init__.py": "", "shop/app.py": APP, "shop/jobs.py": JOBS, "shop/other.py": OTHER, "shop/props.py": PROPS}
    return build_python_graph(tmp_path, files, dead_code=False)


def _edges(graph, kind: EdgeType, source: str) -> dict[str, dict]:
    return {e.target_id: (e.metadata or {}) for e in graph.get_edges(edge_type=kind) if e.source_id == source}


def test_a_function_passed_stored_or_registered_is_referenced_from_its_scope(tmp_path: Path) -> None:
    graph = _graph(tmp_path)
    run = _edges(graph, EdgeType.REFERENCES, f"{APP_ID}:run:Function")
    assert {f"{JOBS_ID}:nightly:Function", f"{APP_ID}:on_done:Function"} <= set(run)
    assert run[f"{JOBS_ID}:nightly:Function"].get("call_line") in (22, 24)  # the Thread target or the submit
    assert set(_edges(graph, EdgeType.REFERENCES, f"{APP_ID}:HANDLERS:Constant")) == {f"{APP_ID}:handle_get:Function"}
    assert set(_edges(graph, EdgeType.REFERENCES, f"{APP_ID}:TOOLS:Constant")) == {
        f"{JOBS_ID}:search:Function",
        f"{JOBS_ID}:fetch:Function",
    }


def test_a_bound_method_passed_as_a_value_is_referenced(tmp_path: Path) -> None:
    refs = _edges(_graph(tmp_path), EdgeType.REFERENCES, f"{APP_ID}:Service.start:Method")
    assert set(refs) == {f"{APP_ID}:Service.loop:Method"}


def test_a_property_read_runs_its_getter_so_it_is_no_reference(tmp_path: Path) -> None:
    refs = _edges(_graph(tmp_path), EdgeType.REFERENCES, "shop/props.py:Box.report:Method")
    assert set(refs) == {"shop/props.py:Box.handler:Method"}  # not size (@property) nor name (@cached_property)


def test_a_lambdas_parameter_hides_a_function_of_the_same_name(tmp_path: Path) -> None:
    files = {"pkg/__init__.py": "", "pkg/app.py": LAMBDAS}
    graph = build_python_graph(tmp_path, files, dead_code=False)
    for kind in (EdgeType.REFERENCES, EdgeType.CALLS):
        assert "pkg/app.py:job:Function" not in _edges(graph, kind, "pkg/app.py:wrap:Function")
    assert "pkg/app.py:job:Function" in _edges(graph, EdgeType.REFERENCES, "pkg/app.py:keep:Function")  # outside it


def _scopes(tmp_path: Path):
    return build_python_graph(tmp_path, {"pkg/__init__.py": "", "pkg/scopes.py": SCOPES, "pkg/lone.py": LONE}, dead_code=False)


def test_a_parameter_hides_a_function_of_the_same_name_in_its_scope_and_the_scopes_inside_it(tmp_path: Path) -> None:
    graph = _scopes(tmp_path)
    for scope in ("by_param", "by_enclosing_param.inner"):
        refs = _edges(graph, EdgeType.REFERENCES, f"pkg/scopes.py:{scope}:Function")
        assert "pkg/scopes.py:job:Function" not in refs, scope


def test_a_nested_def_is_the_name_only_in_its_own_scope_and_the_scopes_inside_it(tmp_path: Path) -> None:
    graph = _scopes(tmp_path)
    targets = {s: set(_edges(graph, EdgeType.REFERENCES, f"pkg/scopes.py:{s}:Function")) for s in ("owner", "user", "own")}
    assert targets["owner"] == {"pkg/scopes.py:owner.helper:Function"}
    assert targets["own"] == {"pkg/scopes.py:own.helper:Function"}
    assert targets["user"] == {"pkg/scopes.py:helper:Function"}  # the module's, not owner's nested helper
    assert _edges(graph, EdgeType.REFERENCES, "pkg/lone.py:user:Function") == {}  # no module helper: nothing to use


def test_a_call_a_shadowing_name_an_unbound_name_or_a_constant_is_no_reference(tmp_path: Path) -> None:
    graph = _graph(tmp_path)
    assert _edges(graph, EdgeType.REFERENCES, f"{APP_ID}:calls_only:Function") == {}
    assert f"{JOBS_ID}:nightly:Function" in _edges(graph, EdgeType.CALLS, f"{APP_ID}:calls_only:Function")
    assert _edges(graph, EdgeType.REFERENCES, f"{APP_ID}:shadowed:Function") == {}
    assert _edges(graph, EdgeType.REFERENCES, f"{APP_ID}:unbound:Function") == {}  # never a match on the name alone
    run = _edges(graph, EdgeType.REFERENCES, f"{APP_ID}:run:Function")
    assert any(t.endswith(":LIMIT:Constant") for t in run)  # a constant is used by who reads it
    assert not any(
        e.type == EdgeType.CALLS and e.target_id == f"{JOBS_ID}:nightly:Function"
        for e in graph.get_edges()
        if e.source_id == f"{APP_ID}:run:Function"
    )  # used, not called


def test_a_constructed_class_reaches_the_init_it_runs(tmp_path: Path) -> None:
    graph = _graph(tmp_path)
    run = _edges(graph, EdgeType.CALLS, f"{APP_ID}:run:Function")
    assert {f"{JOBS_ID}:Worker:Class", f"{JOBS_ID}:Own:Class", f"{JOBS_ID}:Plain:Class"} <= set(run)
    assert not any("__init__" in t for t in run)  # the caller calls the class, as before
    worker = _edges(graph, EdgeType.CALLS, f"{JOBS_ID}:Worker:Class")
    assert worker[f"{JOBS_ID}:Base.__init__:Method"].get("resolution_tier") == "constructor_init"  # inherited
    assert set(_edges(graph, EdgeType.CALLS, f"{JOBS_ID}:Own:Class")) == {f"{JOBS_ID}:Own.__init__:Method"}  # its own
    assert _edges(graph, EdgeType.CALLS, f"{JOBS_ID}:Plain:Class") == {}  # no __init__ in the repository
    assert _edges(graph, EdgeType.CALLS, f"{JOBS_ID}:Base:Class") == {}  # never constructed here


OF_DATACLASS = "from dataclasses import dataclass\n\n\n@dataclass\nclass Base:\n    n: int\n\n    def __post_init__(self): ...\n\n\n"
OF_BASE = "class Base:\n    def __new__(cls, n): return object.__new__(cls)\n    def __init__(self, n): ...\n    def __post_init__(self): ...\n\n\n"
MADE = {
    "init": "class Box:\n    def __init__(self, n): ...\n    def __post_init__(self): ...\n",
    "new": "class Box:\n    def __new__(cls, n): return object.__new__(cls)\n",
    "both": "class Box:\n    def __new__(cls, n): return object.__new__(cls)\n    def __init__(self, n): ...\n",
    "new_of_the_base": OF_BASE + "class Box(Base):\n    def __init__(self, n): ...\n",
    "dataclass": OF_DATACLASS.replace("Base", "Box"),
    "frozen": OF_DATACLASS.replace("Base", "Box").replace("@dataclass", "@dataclass(\n    frozen=True,\n)"),
    "by_its_module": "import dataclasses\n\n\n@dataclasses.dataclass\nclass Box:\n    n: int\n    def __post_init__(self): ...\n",
    "under_another_name": "from dataclasses import dataclass as made\n\n\n@made\nclass Box:\n    n: int\n    def __post_init__(self): ...\n",
    "of_two_dataclasses": OF_DATACLASS + "@dataclass\nclass Box(Base):\n    m: int = 0\n",
    "below_a_dataclass": OF_DATACLASS + "class Box(Base): ...\n",
    "its_own_below_one": OF_DATACLASS + "class Box(Base):\n    def __post_init__(self): ...\n",
    "init_below_one": OF_DATACLASS + "class Box(Base):\n    def __init__(self, n): ...\n",
    "from_a_class_beside": "from dataclasses import dataclass\n" + OF_BASE + "@dataclass\nclass Box(Base):\n    n: int\n",
    "dataclass_with_init": OF_DATACLASS.replace("Base", "Box") + "    def __init__(self, n): ...\n",
    "without_init": "from dataclasses import dataclass\n" + OF_BASE + "@dataclass(init=False)\nclass Box(Base):\n    n: int\n",
    "member_of_an_enum": "from enum import IntEnum\n\n\nclass Box(IntEnum):\n    ONE = 1\n    def __new__(cls, n):\n        made = int.__new__(cls, n)\n"
    "        made._value_ = n\n        return made\n    def __init__(self, n): ...\n",
}  # fmt: skip


def _run_by_python(code: str) -> set[str]:
    """The methods that ``Box(1)`` runs."""
    scope: dict[str, Any] = {"__name__": __name__}  # ``dataclass`` asks for the module of the class
    exec(compile(code, "shop.py", "exec"), scope)
    seen: set[str] = set()

    def note(frame: FrameType, event: str, _: object) -> None:
        if event == "call" and frame.f_code.co_filename == "shop.py":
            seen.add(frame.f_code.co_qualname)

    before = sys.getprofile()
    sys.setprofile(note)
    try:
        scope["Box"](1)
    finally:
        sys.setprofile(before)
    return seen


def test_a_class_reaches_each_method_that_python_runs_to_make_an_object(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, {f"{name}.py": f"{code}\n\ndef use():\n    return Box(1)\n" for name, code in MADE.items()})
    made: dict[str, set[str]] = {name: set() for name in MADE}
    for edge in graph.get_edges(edge_type=EdgeType.CALLS):
        if edge.metadata.get("resolution_tier") == CONSTRUCTOR_INIT and edge.source_id.endswith(":Box:Class"):
            assert edge.confidence == 1.0
            made[edge.source_id.partition(".")[0]].add(edge.target_id.split(":")[1])
    assert made == {name: _run_by_python(code) for name, code in MADE.items()}


def test_an_update_gives_the_methods_of_a_full_build(tmp_path: Path) -> None:
    """Only the file of the base changes: its decorator goes and comes, and its method goes to the class above it."""

    def set_base(code: str):
        return lambda repo: repo.write("base.py", code)

    above = "from dataclasses import dataclass\n\n\nclass Top:\n    def __post_init__(self): ...\n\n\n@dataclass\nclass Base(Top):\n    n: int\n"
    files = {
        "base.py": OF_DATACLASS,
        "box.py": "from base import Base\n\n\nclass Box(Base): ...\n",
        "app.py": "from box import Box\n\n\ndef use():\n    return Box(1)\n",
    }
    changes = [
        ("no dataclass", set_base(OF_DATACLASS.replace("@dataclass\n", ""))),
        ("one again", set_base(OF_DATACLASS)),
        ("from above", set_base(above)),
    ]
    steps = run_replay(tmp_path, changes, initial_files=files)
    assert [step.name for step in steps if step.db_diff] == []
    assert [[*_edges(step.full, EdgeType.CALLS, "box.py:Box:Class")] for step in steps] == [
        [], ["base.py:Base.__post_init__:Method"], ["base.py:Top.__post_init__:Method"],
    ]  # fmt: skip


def test_a_graph_with_constructor_edges_passes_code_intel_check(tmp_path: Path) -> None:
    """The dogfood job failed on main: constructor_init was not a known CALLS tier, so calls_have_known_tier flagged
    every class-to-__init__ edge and `code-intel check` failed on code-intel's own graph."""
    graph = _graph(tmp_path)
    tiers = {(e.metadata or {}).get("resolution_tier") for e in graph.get_edges(edge_type=EdgeType.CALLS)}
    assert "constructor_init" in tiers
    assert check_invariants(graph) == []
