"""Who reads and who sets a variable at the top of a Python file: ``router = APIRouter()``. It is there for this question, as a field is."""

from __future__ import annotations

import builtins
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from code_intel.constants import MAY_RUN, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph, places_of
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_graph
from pipeline import call_tracer
from pipeline._call_tracing import resolver_values

USERS = """import os

router = dict(os.environ)
for each in (1, 2):
    size = each + 1
with open("x") as handle:
    first, (second, *rest) = 1, (2, 3)
if (found := os.environ.get("A")):
    router = dict(found)
else:
    late = {"a": router}
only: int
names = [inner for inner in (1, 2)]


@router.get("/")
def index():
    return handle, first, second, rest, each, size


def switch():
    global router, late
    router = None
    del late


def own(late):
    router = late
    return [late for late in router]


class Page:
    names = names
"""
APP = """import shop.users
from shop import users
from shop.users import found, late as main, router as r


def use():
    r.get("/")
    return users.router.get, main["a"], shop.users.names


def sets():
    users.router = 5
    users.router += 1


def hidden(r, found):
    return r, found


users.include(r)
"""
FILES = {"shop/__init__.py": "", "shop/users.py": USERS, "app.py": APP}


def _uses(graph: KnowledgeGraph, kind: EdgeType, target: str) -> dict[str, list[int]]:
    """Who, and at which lines."""
    return {
        e.source_id.rsplit(":", 1)[0]: [line for line, *_ in places_of(e.metadata)]
        for e in graph.get_edges(edge_type=kind)
        if e.target_id == f"{target}:Variable"
    }


def test_each_statement_at_the_top_that_sets_a_name_makes_a_variable(tmp_path: Path) -> None:
    """``only: int`` sets nothing, ``inner`` is the comprehension's own, ``Page.names`` the class's, and an import binds no variable."""
    graph = build_graph(tmp_path, FILES)
    found = {n.id.split(":")[1]: n.start_line for n in graph.iter_nodes() if n.kind == NodeKind.VARIABLE}
    assert found == {
        "router": 9, "each": 4, "size": 5, "handle": 6, "first": 7, "second": 7, "rest": 7, "found": 8, "late": 11, "names": 13,
    }  # fmt: skip
    ends = {f"shop/users.py:{name}:Variable" for name in found}
    assert {e.type for e in graph.iter_edges() if e.target_id in ends or e.source_id in ends} == {EdgeType.READS, EdgeType.WRITES}


def test_who_reads_and_who_sets_a_variable(tmp_path: Path) -> None:
    graph = build_graph(tmp_path, FILES)
    router = "shop/users.py:router"
    assert _uses(graph, EdgeType.READS, router) == {
        "app.py:app.py": [20], "app.py:sets": [13], "app.py:use": [7, 8], "shop/users.py:index": [16], "shop/users.py:users.py": [11],
    }  # fmt: skip
    assert _uses(graph, EdgeType.WRITES, router) == {"app.py:sets": [12, 13], "shop/users.py:switch": [23], "shop/users.py:users.py": [3]}
    assert _uses(graph, EdgeType.WRITES, "shop/users.py:late") == {"shop/users.py:switch": [24]}
    assert _uses(graph, EdgeType.READS, "shop/users.py:late") == {"app.py:use": [8]}
    assert _uses(graph, EdgeType.READS, "shop/users.py:found") == {"shop/users.py:users.py": [9]}
    assert _uses(graph, EdgeType.READS, "shop/users.py:names") == {"app.py:use": [8], "shop/users.py:Page": [33]}
    assert all(e.confidence == 1.0 for e in graph.get_edges(edge_type=EdgeType.READS))


@pytest.mark.parametrize(
    ("code", "sure"),
    [
        ("from shop import router\n\n\ndef use():\n    return router\n", 1.0),
        ("from shop import *\n\n\ndef use():\n    return router\n", 1.0),
        ("def use():\n    from shop.users import router\n    return router\n", 1.0),
        ("def other():\n    from shop.users import router\n\n\ndef use():\n    return router\n", None),
        ("import os\nif os.name:\n    from shop.users import router\nelse:\n    from shop.more import router\n\n\ndef use():\n    return router\n", MAY_RUN),
        ("from queue import router\n\n\ndef use():\n    return router\n", None),
        ("def use():\n    return router\n", None),
    ],
    ids=["through a package", "by a star", "by its own import", "another function's", "one of two", "a library's", "nobody's"],
)  # fmt: skip
def test_a_name_leads_to_the_variable_that_python_would_take(tmp_path: Path, code: str, sure: float | None) -> None:
    files = {
        "shop/__init__.py": "from shop.users import router\n",
        "shop/users.py": "router = 1\n",
        "shop/more.py": "router = 2\n",
        "app.py": code,
    }
    graph = build_graph(tmp_path, files)
    found = {
        e.confidence
        for e in graph.get_edges(edge_type=EdgeType.READS)
        if e.target_id == "shop/users.py:router:Variable" and e.source_id == "app.py:use:Function"
    }
    assert found == ({sure} if sure else set())


def test_an_update_gives_what_a_full_build_gives(tmp_path: Path) -> None:
    """A variable that comes, goes, gets another name or moves, in a file that others import and that nobody else changes."""

    def set_users(code: str):
        return lambda repo: repo.write("shop/users.py", code)

    def move(repo: Repo) -> None:
        repo.write("shop/users.py", "from shop.more import router\n")
        repo.write("shop/more.py", "router = 3\n")

    app = "from shop import router\nfrom shop.users import late\nimport shop.users as u\n\n\ndef use():\n    return router, late, u.other\n"
    files = {
        "shop/__init__.py": "from .users import router\n",
        "shop/users.py": "def index(): ...\n",
        "app.py": app,
        "far.py": "from app import *\n\n\ndef far():\n    return late\n",
    }
    steps = run_replay(
        tmp_path,
        [
            ("come", set_users("router = 1\nlate = 2\n")),
            ("one more", set_users("router = 1\nlate = 2\nother = 3\n")),
            ("set twice", set_users("router = 1\nlate = 2\nother = 3\nif late:\n    router = 4\n")),
            ("a def now", set_users("def router(): ...\n\n\nlate = 2\n")),
            ("a variable again", set_users("router = 1\n")),
            ("moved", move),
            ("gone", set_users("")),
        ],
        initial_files=files,
    )
    assert [step.name for step in steps if step.db_diff] == []
    users = [_uses(step.full, EdgeType.READS, "shop/users.py:router") for step in steps]
    assert [sorted(each) for each in users] == [["app.py:use"], ["app.py:use"], ["app.py:use"], [], ["app.py:use"], [], []]
    assert sorted(_uses(steps[0].full, EdgeType.READS, "shop/users.py:late")) == ["app.py:use", "far.py:far"]
    assert sorted(_uses(steps[5].full, EdgeType.READS, "shop/more.py:router")) == ["app.py:use"]


AT_THE_TOP = """from shop.users import Cart

pairs = [(1, 2)]
for each in "ab":
    pass
pairs += [(key, each) for key, each in pairs]
other = [each for each in "ab"], (lambda each: each)(1), {each: each for each in "ab"}
third = [each for key in pairs]
carts: list[Cart] = []
sums = [each.total() for each in carts]


class Page:
    names = [each for each in "ab"]
    more = [key for key in each]
"""


def test_a_comprehension_at_the_top_of_a_file_has_names_of_its_own(tmp_path: Path) -> None:
    """As one in a function. What it goes through at first is read outside, and a call on its name is one on an item."""
    files = {"shop/__init__.py": "", "shop/users.py": "class Cart:\n    def total(self): ...\n", "app.py": AT_THE_TOP}
    graph = build_graph(tmp_path, files)
    assert _uses(graph, EdgeType.READS, "app.py:each") == {"app.py:app.py": [8], "app.py:Page": [15]}
    assert [e.source_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.target_id == "shop/users.py:Cart.total:Method"] == [
        "app.py:app.py:File"
    ]


def test_a_name_of_the_package_itself_and_one_beside_a_library(tmp_path: Path) -> None:
    """``from . import app`` asks the package, whose value has its type there; ``fast`` is the library's, or None."""
    package = "class App:\n    def run(self): ...\n\n\napp = App()\ntry:\n    import orjson as fast\nexcept ImportError:\n    fast = None\n"
    files = {
        "shop/__init__.py": package,
        "shop/views.py": "from . import app, fast\n\n\ndef use():\n    app.run()\n    return fast\n",
        "shop/deep/__init__.py": "",
        "shop/deep/views.py": "from .. import app\n\n\ndef use():\n    return app\n",
        "desk.py": "from shop import fast\n\n\ndef use():\n    return fast\n",
    }
    graph = build_graph(tmp_path, files)
    assert _uses(graph, EdgeType.READS, "shop/__init__.py:app") == {"shop/views.py:use": [5], "shop/deep/views.py:use": [5]}
    assert _uses(graph, EdgeType.READS, "shop/__init__.py:fast") == {"shop/views.py:use": [6], "desk.py:use": [5]}
    assert {e.confidence for e in graph.get_edges(edge_type=EdgeType.READS) if e.target_id == "shop/__init__.py:fast:Variable"} == {MAY_RUN}
    assert [e.source_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.target_id == "shop/__init__.py:App.run:Method"] == [
        "shop/views.py:use:Function"
    ]


TRY = "try:\n    from other import rate\nexcept ImportError:\n    rate = 'own'\n"
IMPORTED = {
    "try_it": TRY,
    "written_by_a_build": TRY.replace("other", "missing"),
    "then_set": "from other import rate\nrate = ('own', rate)[0]\n",
    "set_before": "rate = 'own'\nfrom other import rate\n",
    "set_in_a_branch": "from flags import GO\nfrom other import rate\nif GO:\n    rate = 'own'\n",
    "imported_in_a_branch": "from flags import GO\nrate = 'own'\nif GO:\n    from other import rate\n",
    "in_both_branches": "from flags import GO\nif GO:\n    rate = 'own'\nelse:\n    rate = 'own'\n",
}
WAYS = IMPORTED | {f"{name}_star": code.replace("import rate", "import *") for name, code in IMPORTED.items() if "import rate" in code}


def _taken_by_python(code: str) -> set[str]:
    """Whose value ``rate`` has once the file has run: with the other file and without it, and with ``GO`` on and off."""
    taken = set()
    for there, go in ((True, True), (True, False), (False, True), (False, False)):

        def fake(name: str, *_: object, there: bool = there, go: bool = go) -> ModuleType:
            module = ModuleType(name)
            if name != "flags" and not there:
                raise ImportError(name)
            vars(module).update({"GO": go} if name == "flags" else {"rate": name})
            return module

        scope: dict[str, Any] = {"__builtins__": vars(builtins) | {"__import__": fake}}
        try:
            exec(code, scope)
        except ImportError:
            continue  # without it there is no such module
        taken.add(scope["rate"])
    return taken


def test_a_name_that_an_import_binds_too_is_each_that_python_may_take(tmp_path: Path) -> None:
    """``missing.py`` is not in the repository. Who sets the name by ``global`` sets that of the file, and there it can be either from then on."""
    files = {f"{name}.py": f"{code}\n\ndef use():\n    return rate\n" for name, code in WAYS.items()}
    files |= {
        "other.py": "rate = 7\n",
        "flags.py": "GO = True\n",
        "far.py": "import try_it\nfrom try_it import rate\n\n\ndef far():\n    return rate, try_it.rate\n",
    }
    files["sets.py"] = (
        "rate = 'own'\nfrom other import *\n\n\ndef sets():\n    global rate\n    rate = 3\n\n\ndef use():\n    return rate\n"
    )
    graph = build_graph(tmp_path, files)
    found: dict[str, dict[str, float]] = {name.removesuffix(".py"): {} for name in files}
    for edge in graph.iter_edges():  # a value made with that of a star is a constant: ``REFERENCES``
        if edge.source_id.endswith(("use:Function", "far:Function")) and edge.target_id.split(":")[1] == "rate":
            found[edge.source_id.split(".")[0]][edge.target_id.split(".")[0]] = edge.confidence
    for name, code in WAYS.items():
        taken = {name if each == "own" else each for each in _taken_by_python(code)}
        assert found[name] == {each: 1.0 if len(taken) == 1 else MAY_RUN for each in taken - {"missing"}}, name
    assert found["far"] == {"try_it": MAY_RUN, "other": MAY_RUN}
    assert found["sets"] == {"sets": MAY_RUN, "other": MAY_RUN}
    assert {e.target_id: e.confidence for e in graph.get_edges(edge_type=EdgeType.WRITES) if e.source_id == "sets.py:sets:Function"} == {
        "sets.py:rate:Variable": 1.0
    }


def test_a_star_of_the_library_is_asked_by_its_text(tmp_path: Path) -> None:
    """``colorsys`` has no ``size``, and nobody need have loaded it to know; of a module that is not there it can come."""
    use = "\n\ndef use():\n    return size, rgb_to_hsv\n"
    files = {f"{module}_user.py": f"size = rgb_to_hsv = None\nfrom {module} import *\n{use}" for module in ("colorsys", "unknown")}
    graph = build_graph(tmp_path, files)
    found = {e.target_id.rsplit(":", 1)[0]: e.confidence for e in graph.get_edges(edge_type=EdgeType.READS)}
    assert found == {
        "colorsys_user.py:size": 1.0, "colorsys_user.py:rgb_to_hsv": MAY_RUN,
        "unknown_user.py:size": MAY_RUN, "unknown_user.py:rgb_to_hsv": MAY_RUN,
    }  # fmt: skip


def test_an_update_sees_the_file_that_an_import_waits_for(tmp_path: Path) -> None:
    """``missing.py`` comes, loses its name and goes: who reads the name, here and in another file, is told as after a full build."""
    files = {
        "desk.py": f"{WAYS['written_by_a_build']}\n\ndef use():\n    return rate\n",
        "far.py": "from desk import rate\n\n\ndef far():\n    return rate\n",
    }

    def write(code: str):
        return lambda repo: repo.write("missing.py", code)

    steps = run_replay(
        tmp_path, [("comes", write("rate = 7\n")), ("lacks it", write("size = 7\n")), ("has it", write("rate = 8\n"))], initial_files=files
    )
    assert [step.name for step in steps if step.db_diff] == []
    assert [sorted(_uses(step.full, EdgeType.READS, "missing.py:rate")) for step in steps] == [
        ["desk.py:use", "far.py:far"],
        [],
        ["desk.py:use", "far.py:far"],
    ]


def test_a_file_beside_a_star_is_gone_through_once_for_all_its_names(tmp_path, monkeypatch):
    """Which statements bind a name is read of the file, not anew for each name that somebody reads."""
    read: list[int] = []
    binders = call_tracer.Binders
    monkeypatch.setattr(resolver_values, "Binders", lambda tree: (read.append(1), binders(tree))[1])
    names = [f"v{n}" for n in range(30)]
    code = "from many import *\n" + "".join(f"{name} = 1\n" for name in names) + "\n\ndef use():\n    return [" + ", ".join(names) + "]\n"
    graph = build_graph(tmp_path, {"many.py": "v0 = 0\n", "app.py": code})
    assert sum(e.target_id.startswith("app.py:v") for e in graph.get_edges(edge_type=EdgeType.READS)) == len(names)
    assert read == [1]
