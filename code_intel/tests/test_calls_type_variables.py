"""Python: a parameter or a result that is written as ``T``, with ``T = TypeVar("T", bound=Cart)``, is a Cart, or an object of a class below it."""

from __future__ import annotations

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.differential import run_replay
from code_intel.tests.graph_fixture import build_python_graph

LIB = """from typing import Any, Generic, TypeVar

_S = TypeVar("_S", bound="Session")
_E = TypeVar("_E", "Session", "Query")
_A = TypeVar("_A")


class Session:
    def query(self) -> "Query": ...


class Query:
    def all(self): ...


class sessionmaker(Generic[_S]):
    def __init__(self, bind=None): ...

    def __call__(self, **more: Any) -> _S: ...


def either(kind) -> _E: ...
def anything(x) -> _A: ...
"""


def _calls(graph) -> set[tuple[str, float]]:
    return {
        (e.target_id.split(":")[1], e.confidence)
        for e in graph.get_edges(edge_type=EdgeType.CALLS)
        if e.source_id.split(":")[1].rpartition(".")[2] == "user" and e.target_id.split(":")[1].split(".")[0] in ("Session", "Query")
    }


def test_one_of_several_classes_is_possible_and_one_without_a_bound_is_nothing(tmp_path):
    code = "from lib import anything, either\n\n\ndef user():\n    either(1).query()\n    anything(1).query()\n"
    assert _calls(build_python_graph(tmp_path, {"lib.py": LIB, "app.py": code})) == {("Session.query", 0.6)}


@pytest.mark.parametrize("ret", ["_S", "'_S'", "_S | None", "Optional[_S]"])
def test_however_it_is_written(tmp_path, ret):
    lib = LIB.replace("import Any, Generic, TypeVar", "import Any, Generic, Optional, TypeVar") + f"def make() -> {ret}: ...\n"
    code = "from lib import make\n\n\ndef user():\n    make().query()\n"
    assert _calls(build_python_graph(tmp_path, {"lib.py": lib, "app.py": code})) == {("Session.query", 0.8)}


def test_a_parameter_is_one_of_what_it_is_bound_to(tmp_path):
    code = "from lib import _A, _S\n\n\ndef user(s: _S, a: _A) -> _S:\n    s.query()\n    a.query()\n    return s\n"
    assert _calls(build_python_graph(tmp_path, {"lib.py": LIB, "app.py": code})) == {("Session.query", 0.8)}


def test_a_method_that_gives_its_own_object_gives_one_of_its_class(tmp_path):
    code = (
        "from typing import TypeVar\n\nT = TypeVar('T', bound='Base')\n\n\nclass Base:\n    def me(self: T) -> T: ...\n    def go(self): ...\n\n\n"
        "class Session(Base):\n    def go(self): ...\n\n\ndef user(): Session().me().go()\n"
    )
    assert _calls(build_python_graph(tmp_path, {"app.py": code})) == {("Session", 1.0), ("Session.go", 0.8)}


def test_an_update_follows_the_bound(tmp_path):
    lib = LIB + "def make() -> _S: ...\n"
    files = {
        "lib.py": lib,
        "app.py": "from lib import make\n\n\ndef user(): make().query().all()\n",
        **{f"beside/{i}.py": f"N = {i}\n" for i in range(12)},
    }
    none = lib.replace('TypeVar("_S", bound="Session")', 'TypeVar("_S")')
    steps = run_replay(
        tmp_path, [("none", lambda r: r.write("lib.py", none)), ("back", lambda r: r.write("lib.py", lib))], initial_files=files
    )
    assert [(step.incremental_path_taken, step.db_diff, len(_calls(step.full))) for step in steps] == [(True, "", 0), (True, "", 2)]


@pytest.mark.parametrize("ret", ["_S", "list[_S]", "Iterator[_S]", "_S | None"])
def test_what_an_argument_decides_is_not_the_bound(tmp_path, ret):
    """``find(Big)`` gives a Big: nothing is said of it, for ``Session`` would be too little."""
    lib = (
        LIB.replace("import Any, Generic, TypeVar", "import Any, Generic, Iterator, TypeVar")
        + f"def find(kind: type[_S], n: int = 0) -> {ret}: ...\n"
    )
    use = "find(Big)" if ret in ("_S", "_S | None") else "next(iter(find(Big)))"
    code = f"from lib import Session, find\n\n\nclass Big(Session):\n    def query(self): ...\n    def own(self): ...\n\n\ndef user():\n    x = {use}\n    x.query()\n    x.own()\n"
    assert not {name for name, sure in _calls(build_python_graph(tmp_path, {"lib.py": lib, "app.py": code})) if sure >= 0.8}


@pytest.mark.parametrize("ret", ["_S | Query", "Query | _S | None", "Union[_S, Query]"])
def test_beside_another_class_the_bound_is_possible_all_the_same(tmp_path, ret):
    lib = LIB.replace("import Any, Generic, TypeVar", "import Any, Generic, TypeVar, Union") + f"def either_of(x: _S) -> {ret}: ...\n"
    code = "from lib import Session, either_of\n\n\ndef user():\n    either_of(Session()).query()\n"
    assert ("Session.query", 0.6) in _calls(build_python_graph(tmp_path, {"lib.py": lib, "app.py": code}))


OTHER = "\n\nclass Other:\n    def query(self): ...\n\n\n_O = TypeVar('_O', bound=Other)\n_W = TypeVar('_W', bound=Session)\n_F = TypeVar('_F')\n\n\n"
FOUND = """class Found(Generic[_S]):
    def results(self, kind: type[_F] | None = None) -> {0}: ...


def user(found: Found[Session]):
    for each in found.results(): each.query()
"""


@pytest.mark.parametrize(
    ("ret", "links"),
    {
        "Iterator[_S | _F]": {("Session.query", 0.6)},
        "Iterator['_S | _F']": {("Session.query", 0.6)},
        "'Iterator[_S | _F]'": {("Session.query", 0.6)},
        "Iterator[Union[_S, _F]]": {("Session.query", 0.6)},
        "Iterator[Optional[_S | _F]]": {("Session.query", 0.6)},
        "Iterator[_S | _O]": {("Session.query", 0.6), ("Other.query", 0.6)},
        "Iterator[_S | _W]": {("Session.query", 0.8)},
        "list[_S | Other]": {("Session.query", 0.6), ("Other.query", 0.6)},
        "Iterator[_F]": set(),
        "Iterator[_S]": set(),
        "Iterator[_S | None]": set(),
        "Iterator[Optional[_S]]": set(),
        "list[_S]": set(),
    }.items(),
)
def test_beside_another_in_what_a_loop_goes_through(tmp_path, ret, links):
    """Textual: ``results(Tab)`` is an ``Iterator[QueryType | ExpectType]``."""
    lib = LIB.replace("import Any, Generic, TypeVar", "import Any, Generic, Iterator, Optional, TypeVar, Union") + OTHER + FOUND.format(ret)
    graph = build_python_graph(tmp_path, {"lib.py": lib})
    found = {
        (e.target_id.split(":")[1], e.confidence) for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id.split(":")[1] == "user"
    }
    assert found - {("Found.results", 0.8)} == links


@pytest.mark.parametrize("use", ["client.request('x').read()", "r = client.get() if x else client.request('x')\n    r.read()"])
def test_a_name_with_two_imports_in_a_result_and_a_parameter(tmp_path, use):
    """Starlette's ``TestClient``, with ``httpx`` or ``httpx2``."""
    code = (
        "try:\n    import httpx2 as httpx\nexcept ImportError:\n    import httpx\n\n\n"
        "class Client(httpx.Client):\n    def request(self, url: httpx.URL) -> httpx.Response: ...\n\n"
        "    def get(self) -> httpx.Response: ...\n\n\n"
        f"def user(client: Client, x):\n    {use}\n"
    )
    graph = build_python_graph(tmp_path, {"app.py": code})
    assert "Client.request" in {e.target_id.split(":")[1] for e in graph.get_edges(edge_type=EdgeType.CALLS)}


GENERIC = """from typing import Generic, TypeVar


class Base:
    def common(self): ...

    @property
    def value(self): ...


class Text(Base):
    @property
    def value(self): ...


class Rds(Base):
    @property
    def value(self): ...

    def describe(self): ...

    def find(self, x):
        backend = stores["1"]["us"] if x else self
        backend.describe()


T = TypeVar("T", bound=Base)
W = TypeVar("W", bound=Base)


class Elements(Generic[T]):
    first: T

    def __getitem__(self, at: int) -> T: ...


class Widgets(Elements[W], Generic[W]): ...


class Store(dict[str, T]):
    def __getitem__(self, name: str) -> T: ...


class Stores(dict[str, Store[T]]):
    def __init__(self, kind: type[T]): ...

    def __getitem__(self, name: str) -> Store[T]: ...


stores = Stores(Rds)


class Page:
    widgets: Widgets[Text]


def by_place(page: Page): page.widgets[0].value


def by_name(page: Page): page.widgets.first.value


def inside(each: T): each.common()
"""


def test_what_the_class_was_made_with_is_not_the_bound(tmp_path):
    """Streamlit: ``at.time_input[0].value``, of ``WidgetList[TimeInput]``, is no other element's; Moto: ``backends[account][region]`` or ``self``."""
    graph = build_python_graph(tmp_path, {"app.py": GENERIC})
    links = {(e.source_id.split(":")[1], e.target_id.split(":")[1]) for e in graph.get_edges(edge_type=EdgeType.CALLS)}
    assert {target for user, target in links if user in ("by_place", "by_name") and target.endswith(".value")} <= {"Text.value"}
    assert ("Rds.find", "Rds.describe") in links and ("inside", "Base.common") in links


@pytest.mark.parametrize("order", [("first", "second"), ("second", "first")])
def test_what_a_function_gives_is_the_same_whoever_asks_first(tmp_path, order):
    """A name in its annotation is what it is around the function, not what a caller imports under that name."""
    callers = {
        "first": "def first(x):\n    from a import T\n    return find(x).run(), T\n",
        "second": "def second(x):\n    return find(x).run()\n",
    }
    files = {
        "a.py": "from typing import TypeVar\n\nT = TypeVar('T')\n",
        "b.py": "class T:\n    def run(self): ...\n",
        "top.py": "\n\n".join(["from b import T\n", "def find(kind: T) -> T:\n    return kind\n", *(callers[each] for each in order)]),
        "inside.py": """from a import T


def third(x):
    from b import T

    def find(kind: T) -> T:
        return kind

    return find(x).run()
""",
    }
    graph = build_python_graph(tmp_path, files)
    calls = graph.get_edges(edge_type=EdgeType.CALLS)
    assert {e.source_id.split(":")[1] for e in calls if e.target_id == "b.py:T.run:Method"} == {"first", "second", "third"}
