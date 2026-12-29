"""The type checker's answers in the graph: what it says decides, our own rules go on where it is silent, and nothing of the
project is run."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.graph import KnowledgeGraph, places_of
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph, write_repo
from pipeline.call_tracer import trace_calls
from pipeline.checker import Answers, Declaration, native_program
from pipeline.languages.python_checker import PythonAnswers, _Modules, _number, _read, ask, ask_again, ask_project, search_path
from pipeline.symbol_table import SymbolTable

LIB = "class Cart:\n    def total(self): ...\n\n\nclass Box:\n    def total(self): ...\n"
APP = 'from lib import Box, Cart\n\n\ndef use(x, table):\n    "é"; x.total()\n    table[0](1).total()\n'
TOTAL, BOX_TOTAL = Declaration("lib.py", 2, 8), Declaration("lib.py", 6, 8)
CALL, SECOND = ("app.py", 5, 12), ("app.py", 6, 16)


def _calls(root: Path, answers: Answers | None, app: str = APP) -> dict[str, float]:
    graph = build_python_graph(root, {"lib.py": LIB, "app.py": app}, dead_code=False)
    graph.remove_edges(list(graph.get_edges(edge_type=EdgeType.CALLS)))
    trace_calls(graph, SymbolTable(), root, answers=answers)
    return {e.target_id.split(":")[1]: e.confidence for e in graph.get_edges(edge_type=EdgeType.CALLS) if ":use:" in e.source_id}


@pytest.mark.parametrize(
    ("said", "links"),
    [
        ([TOTAL], {"Cart.total": 1.0}),
        ([TOTAL, BOX_TOTAL], {"Cart.total": MAY_RUN, "Box.total": MAY_RUN}),
        ([TOTAL._replace(everywhere=False)], {"Cart.total": MAY_RUN}),
        ([TOTAL._replace(line=99, qualified="Cart.total")], {"Cart.total": 1.0}),  # another branch or overload
        ([], {}),
    ],
)
def test_what_the_checker_says_is_the_link(tmp_path, said, links):
    assert _calls(tmp_path / "repo", Answers({CALL: said})) == links


def test_it_answers_for_a_call_that_our_rules_cannot_read(tmp_path):
    calls = _calls(tmp_path / "repo", Answers({SECOND: [BOX_TOTAL]}))
    assert calls == {"Box.total": 1.0, "Cart.total": 0.6}  # the second is what ``x``, of which nobody says anything, may be


def test_our_rules_go_on_where_it_is_silent_or_names_no_symbol(tmp_path):
    app = "from lib import Cart\n\n\ndef use():\n    cart = Cart()\n    cart.total()\n"
    ours = _calls(tmp_path / "none", None, app)
    assert ours["Cart.total"] == 0.8
    assert _calls(tmp_path / "silent", Answers(), app) == ours
    assert _calls(tmp_path / "variable", Answers({("app.py", 6, 9): [Declaration("app.py", 5, 4)]}), app) == ours
    assert "Cart.total" not in _calls(tmp_path / "outside", Answers({("app.py", 6, 9): []}), app)


def test_a_parameter_is_not_the_function_on_its_line(tmp_path):
    app = "def use(f): f(); use(f)\n"
    root = tmp_path / "repo"
    graph = build_python_graph(root, {"app.py": app}, dead_code=False)
    graph.remove_edges(list(graph.get_edges(edge_type=EdgeType.CALLS)))
    answers = Answers({("app.py", 1, 12): [Declaration("app.py", 1, 8)]})
    trace_calls(graph, SymbolTable(), root, answers=answers)
    use = "app.py:use:Function"
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id=use)
    assert [(edge.target_id, places_of(edge.metadata)) for edge in calls] == [(use, [[1, 17]])]


def test_a_method_that_calls_itself_keeps_its_link(tmp_path):
    app = "class A:\n    def use(self): self.use()\n"
    root = tmp_path / "repo"
    graph = build_python_graph(root, {"app.py": app}, dead_code=False)
    before = {(e.source_id, e.target_id) for e in graph.get_edges(edge_type=EdgeType.CALLS)}
    trace_calls(graph, SymbolTable(), root, answers=Answers({("app.py", 2, 24): [Declaration("app.py", 2, 8)]}))
    assert {(e.source_id, e.target_id) for e in graph.get_edges(edge_type=EdgeType.CALLS)} == before != set()


def test_python_finds_modules_from():
    files = ["setup.py", "src/shop/__init__.py", "src/shop/cart/__init__.py", "src/shop/cart/a.py", "tests/test_a.py", "tools/x/run.py"]
    assert search_path(files) == ["src", "", "tests", "tools/x"]
    assert search_path([*files, "libs/core/core/__init__.py"]) == ["libs/core", "src", "", "tests", "tools/x"]
    assert search_path(["a.py", "x/b.py"]) == ["", "x"]
    assert search_path(["src/a/__init__.py", "tests/__init__.py"]) == ["src", ""]


needs_pyrefly = pytest.mark.skipif(native_program("python") is None, reason="pyrefly is not installed")


@needs_pyrefly
def test_pyrefly_names_the_declarations(tmp_path):
    root = write_repo(tmp_path / "repo", {"lib.py": LIB, "app.py": 'from lib import Cart\nimport os\n"é"; Cart().total(); os.getcwd()\n'})
    answers = ask(root, ["lib.py", "app.py"])
    assert answers is not None
    assert answers.at("app.py", 3, 13) == [Declaration("lib.py", 2, 8, "Cart.total")]
    assert answers.at("app.py", 3, 25) == []  # outside
    assert answers.at("app.py", 3, 0) is None


SEVERAL = [
    ("x.total()", {"Cart.total": MAY_RUN, "Box.total": MAY_RUN, "Sub.total": MAY_RUN}),
    ('"é😀", x.total()', {"Cart.total": MAY_RUN, "Box.total": MAY_RUN, "Sub.total": MAY_RUN}),  # in bytes, in characters
    ("(z if c else x).total()", {"Cart.total": MAY_RUN, "Box.total": MAY_RUN, "Sub.total": MAY_RUN}),
    ("k()", {"Cart": MAY_RUN, "Box": MAY_RUN}),
    ("y.close()", {"Box.close": MAY_RUN}),  # or the socket's own
    ("z.total()", {"Cart.total": 1.0, "Sub.total": MAY_RUN}),
    ("Cart().total()", {"Cart": 1.0, "Cart.total": 1.0}),
    ("y.recv(1)", {}),
    ("if isinstance(x, Box): x.total()", {"Box.total": 1.0}),
    ("w.total()", {"Cart.total": MAY_RUN, "Sub.total": MAY_RUN}),
    ("g = x.total if c else z.total; g()", {"Cart.total": MAY_RUN, "Box.total": MAY_RUN, "Sub.total": MAY_RUN}),
    ("g = x.total; g()", {"Cart.total": MAY_RUN, "Box.total": MAY_RUN, "Sub.total": MAY_RUN}),
    ("g = (z if c else x).total; g()", {"Cart.total": MAY_RUN, "Box.total": MAY_RUN, "Sub.total": MAY_RUN}),
    ("g = y.close; g()", {"Box.close": MAY_RUN}),
    ("g = Cart().total; g()", {"Cart": 1.0, "Cart.total": 1.0}),
]
SEVERAL_APP = (
    "import socket\nfrom lib import Box, Cart, Sub\n\n\n"
    "def use(x: Cart | Box, y: socket.socket | Box, z: Cart, w: Cart | Sub, k: type[Cart] | type[Box], c):\n    {call}\n"
)


@pytest.fixture(scope="module")
def several(tmp_path_factory) -> KnowledgeGraph:
    """One build for all of `SEVERAL`, each in a file of its own."""
    root = tmp_path_factory.mktemp("several") / "repo"
    lib = LIB + "    def close(self): ...\n\n\nclass Sub(Cart):\n    def total(self): ...\n"
    files = {f"app{n}.py": SEVERAL_APP.format(call=call) for n, (call, _) in enumerate(SEVERAL)}
    graph = build_python_graph(root, {"lib.py": lib, **files}, dead_code=False)
    graph.remove_edges(list(graph.get_edges(edge_type=EdgeType.CALLS)))
    return trace_calls(graph, SymbolTable(), root, answers=ask_project(graph, root))


@needs_pyrefly
@pytest.mark.parametrize("n", range(len(SEVERAL)), ids=[call for call, _ in SEVERAL])
def test_a_value_of_one_of_several_types_may_call_each(several, n):
    calls = several.get_edges(edge_type=EdgeType.CALLS, source_id=f"app{n}.py:use:Function")
    assert {e.target_id.split(":")[1]: e.confidence for e in calls} == SEVERAL[n][1]
    assert len(calls) == len(SEVERAL[n][1])  # one call counts once for a function, by however many ways it leads there


@needs_pyrefly
@pytest.mark.parametrize(("n", "sure"), [(-4, MAY_RUN), (-3, MAY_RUN), (-2, MAY_RUN), (-1, 1.0)])
def test_a_method_that_is_taken_from_one_of_several_types_may_be_each(several, n, sure):
    n %= len(SEVERAL)
    taken = several.get_edges(edge_type=EdgeType.REFERENCES, source_id=f"app{n}.py:use:Function")
    sure_of = {e.target_id.split(":")[1]: e.confidence for e in taken if e.target_id.endswith(":Method")}
    assert sure_of == {name: sure for name in SEVERAL[n][1] if name not in ("Cart", "Sub.total")}


PROPERTIES = """
class Item: ...
def helper(): ...
class Net:
    def run(self): ...
    @property
    def kind(self) -> type[Item]: return Item
    @property
    def helps(self): return helper
    @property
    def runs(self): return self.run
    @property
    def total(self): return Cart().total
    @cached_property
    def kept(self) -> type[Item]: return Item
    @property
    def either(self) -> type[Item]: return Item
    @property
    def given(self): return helper
    def inside(self): return self.kind
    def __init__(self): self.light = Light()
class Light:
    def __call__(self): ...
class Tax:
    def __init__(self, given): self.given = given
    @property
    def kind(self) -> type[Item]: return Item
    def either(self): ...
"""
#: What is read of `x`, a Net, or of `u`, a Net or a Tax, and what that runs or takes. The value of a property is not told of.
READ = {
    "[x.kind]": {"Net.kind": 1.0},
    "k = x.kind; k()": {"Net.kind": 1.0, "Item": 1.0},
    "k = u.kind; k()": {"Net.kind": MAY_RUN, "Tax.kind": MAY_RUN, "Item": MAY_RUN},
    "[x.helps]": {"Net.helps": 1.0},
    "k = x.helps; k()": {"Net.helps": 1.0, "helper": 1.0},
    "k = x.total; k()": {"Net.total": 1.0, "Cart.total": 1.0},
    "[x.runs]": {"Net.runs": 1.0},
    "[x.total]": {"Net.total": 1.0},  # its value is a method of the same name
    "[x.kept]": {"Net.kept": 1.0},
    "[Net().kind]": {"Net": 1.0, "Net.kind": 1.0},
    "[u.kind]": {"Net.kind": MAY_RUN, "Tax.kind": MAY_RUN},
    "[u.either]": {"Net.either": MAY_RUN, "Tax.either": MAY_RUN},
    "[u.given]": {"Net.given": MAY_RUN},
    "k = x.light; k()": {"Light.__call__": 1.0},
}


@needs_pyrefly
def test_a_property_that_gives_a_class_or_a_function_runs_where_it_is_read(tmp_path):
    lib = f"from functools import cached_property\n{LIB}{PROPERTIES}"
    head = "from lib import Net, Tax\n\n\ndef use(x: Net, u: Net | Tax):\n"
    root = tmp_path / "repo"
    uses = {f"app{n}.py": f"{head}    {read}\n" for n, read in enumerate(READ)}
    graph = build_python_graph(root, {"lib.py": lib} | uses, dead_code=False)
    graph.remove_edges([e for kind in (EdgeType.CALLS, EdgeType.REFERENCES) for e in graph.get_edges(edge_type=kind)])
    trace_calls(graph, SymbolTable(), root, answers=ask_project(graph, root))
    said: dict[str, dict[str, float]] = {}
    for edge in (e for kind in (EdgeType.CALLS, EdgeType.REFERENCES) for e in graph.get_edges(edge_type=kind)):
        by, name, _ = edge.source_id.split(":")
        if name in ("use", "Net.inside"):
            said.setdefault(by if name == "use" else name, {})[edge.target_id.split(":")[1]] = edge.confidence
    assert said == {f"app{n}.py": READ[read] for n, read in enumerate(READ)} | {"Net.inside": {"Net.kind": 1.0}}


@needs_pyrefly
def test_an_object_that_can_be_called_is_not_its_call_method(tmp_path):
    lib = "class Light:\n    def __call__(self): ...\n\n\nclass Shop:\n    def __init__(self):\n        self.light = Light()\n"
    root = tmp_path / "repo"
    graph = build_python_graph(
        root, {"lib.py": lib, "app.py": "from lib import Shop\n\n\ndef use(x: Shop):\n    print(x.light)\n"}, dead_code=False
    )
    trace_calls(graph, SymbolTable(), root, answers=ask_project(graph, root))
    assert not [e for e in graph.iter_edges() if e.source_id == "app.py:use:Function" and "__call__" in e.target_id]


@needs_pyrefly
def test_a_class_inside_a_class_is_not_the_one_of_the_same_name(tmp_path):
    lib = "class Row: ...\n\n\nclass Outer:\n    class Row: ...\n"
    app = "from lib import Outer\n\n\ndef use(k: type[Outer.Row]):\n    k()\n"
    root = tmp_path / "repo"
    graph = build_python_graph(root, {"lib.py": lib, "app.py": app}, dead_code=False)
    graph.remove_edges(list(graph.get_edges(edge_type=EdgeType.CALLS)))
    trace_calls(graph, SymbolTable(), root, answers=ask_project(graph, root))
    assert {e.target_id: e.confidence for e in graph.get_edges(edge_type=EdgeType.CALLS)} == {"lib.py:Outer.Row:Class": 1.0}


@needs_pyrefly
def test_projects_that_have_files_of_one_name_are_told_apart(tmp_path):
    """Each project of a repository has its ``tests/common.py``: all are the module ``tests.common``, and what each defines is its own."""
    text = "def helper(): ...\n\n\ndef use():\n    helper()\n"
    files = {f"{project}/{project}_app/__init__.py": "" for project in ("one", "two")}
    files |= {
        "one/tests/common.py": text,
        "two/tests/common.py": "\n" + text,
        "two/tests/start.py": "from tests.common import use\n\nuse()\n",
    }
    root = write_repo(tmp_path / "repo", files)
    answers = ask(root, files)
    assert answers is not None
    assert answers.at("one/tests/common.py", 5, 4) == [Declaration("one/tests/common.py", 1, 4, "helper")]
    assert answers.at("two/tests/common.py", 6, 4) == [Declaration("two/tests/common.py", 2, 4, "helper")]
    # What an import finds is the first of the search path, whichever file was read first; both reports say the same of it.
    assert answers.at("two/tests/start.py", 3, 0) == answers.called("two/tests/start.py", (3, 0, 3, 5))


@needs_pyrefly
def test_what_is_defined_in_a_function_has_its_place_and_no_full_name(tmp_path):
    """Else it could be taken for the module's own of that name."""
    text = "class User: ...\n\n\ndef one():\n    class User:\n        def go(self): ...\n\n    return User().go()\n\n\nUser()\n"
    root = write_repo(tmp_path / "repo", {"a.py": text})
    answers = ask(root, ["a.py"])
    assert answers is not None
    assert {(d.line, d.qualified) for found in answers.calls.values() for d in found} == {(5, ""), (6, ""), (1, "User")}


@needs_pyrefly
def test_what_no_type_can_decide_stays_possible(tmp_path):
    """Which import runs, whether a subclass sets an attribute again, that ``json`` is Python's own: the checker names one."""
    files = {
        "one.py": "def make(): ...\n",
        "two.py": "def make(): ...\n",
        "either.py": "try:\n    from one import make\nexcept ImportError:\n    from two import make\n\n\ndef use():\n    make()\n",
        "held.py": (
            "class Box: ...\n\n\nclass Crate: ...\n\n\nclass Maker:\n    box = Box\n\n    def use(self):\n        return self.box()\n\n\n"
            "class Sub(Maker):\n    box = Crate\n"
        ),
        "tools/json.py": "class Text:\n    def strip(self): ...\n\n\ndef loads(text) -> Text: ...\n\n\ndef here(t: Text):\n    t.strip()\n",
        "tools/run.py": "from json import loads\n\n\ndef use():\n    loads('1').strip()\n",
        "star.py": "from one import *\nfrom two import make\n",
        "after.py": "import star\n\n\ndef use():\n    star.make()\n",
        "library.py": "from gettext import gettext as _\n\n\ndef use():\n    _('text')\n",
        "app.py": "import json\n\n\ndef use():\n    json.loads('1')\n",
    }
    root = tmp_path / "repo"
    graph = build_python_graph(root, files, dead_code=False)
    graph.remove_edges(list(graph.get_edges(edge_type=EdgeType.CALLS)))
    trace_calls(graph, SymbolTable(), root, answers=ask_project(graph, root))
    found: dict[str, dict[str, float]] = {}
    for e in graph.get_edges(edge_type=EdgeType.CALLS):
        found.setdefault(e.source_id.rsplit(":", 1)[0], {})[e.target_id.rsplit(":", 1)[0]] = e.confidence
    assert found == {
        "either.py:use": {"one.py:make": MAY_RUN, "two.py:make": MAY_RUN},
        "held.py:Maker.use": {"held.py:Box": MAY_RUN, "held.py:Crate": MAY_RUN},
        "after.py:use": {"two.py:make": 1.0},  # bound again after the star, pyrefly names the first
        "library.py:use": {"<external>:gettext": 1.0},
        "tools/run.py:use": {"tools/json.py:loads": MAY_RUN, "tools/json.py:Text.strip": MAY_RUN},  # by how the script is started
        "tools/json.py:here": {"tools/json.py:Text.strip": 1.0},
    }


@needs_pyrefly
def test_a_project_under_src_that_says_its_name(tmp_path):
    """The index calls it by that name, and a module of it has two: ``shop.cart`` and ``src.shop.cart``."""
    files = {
        "pyproject.toml": '[project]\nname = "shop"\nversion = "1.0"\n',
        "src/shop/__init__.py": "",
        "src/shop/cart.py": LIB,
        "src/shop/app.py": "def use():\n    from .cart import Cart\n    Cart().total()\n",
        "tests/test_cart.py": "from shop.cart import Cart\nCart().total()\n",
    }
    root = write_repo(tmp_path / "repo", files)
    answers = ask(root, [path for path in files if path.endswith(".py")])
    assert answers is not None
    total = [Declaration("src/shop/cart.py", 2, 8, "Cart.total")]
    assert (answers.at("src/shop/app.py", 3, 11), answers.at("tests/test_cart.py", 2, 7)) == (total, total)


@needs_pyrefly
def test_nothing_of_the_project_is_run_or_read_as_settings(tmp_path):
    """Its own settings name an interpreter, which pyrefly would start."""
    trap = tmp_path / "trap"
    root = tmp_path / "repo"
    write_repo(
        root,
        {"app.py": f"open({str(trap)!r}, 'w')\n", "conftest.py": f"open({str(trap)!r}, 'w')\n", "bin/python": f"#!/bin/sh\ntouch {trap}\n"},
    )
    (root / "bin/python").chmod(0o755)
    (root / "pyrefly.toml").write_text('python-interpreter-path = "bin/python"\nproject-excludes = ["**"]\n')
    (root / "pyproject.toml").write_text('[tool.pyrefly]\npython-interpreter-path = "bin/python"\n')
    answers = ask(root, ["app.py", "conftest.py"])
    assert answers is not None and answers.at("app.py", 1, 0) == []
    assert not trap.exists()


@needs_pyrefly
def test_a_file_of_any_name_is_asked(tmp_path):
    """None is taken for an option, a pattern or a hidden file, or keeps the others from their answers."""
    names = ["-x.py", "b[1].py", "c d.py", "e*.py", "i{1,2}.py", "é'\".py", ".github/scripts/g.py", "a.py"]
    names += ["a\u00a0b.py", "a\u2009b.py", "a\tb.py", "a\nb.py", "a\x7fb.py", "a\u200bb.py"]  # spaces of all kinds, and what no text shows
    root = write_repo(tmp_path / "r[1] é", dict.fromkeys(names, "def f(): ...\n\n\nf()\n") | {"other.py": "x = 1\n"})
    no_text = "\udcff.py"  # as Python reads a name that is no UTF-8: it cannot be asked, the others can
    answers = ask(root, [*names, no_text], [*names, no_text, "other.py"])
    assert answers is not None
    assert {name: answers.at(name, 4, 0) for name in names} == {name: [Declaration(name, 1, 4, "f")] for name in names}
    assert answers.digests.keys() == set(names)


@needs_pyrefly
def test_a_project_that_is_opened_through_a_link(tmp_path):
    root = write_repo(tmp_path / "real", {"a.py": "def f(): ...\n\n\nf()\n"})
    (tmp_path / "link").symlink_to(root)
    answers, through = ask(root, ["a.py"]), ask(tmp_path / "link", ["a.py"])
    assert answers is not None and through == answers  # the digests too: asked twice, a file that is as it was says the same
    assert answers.at("a.py", 4, 0) == answers.called("a.py", (4, 0, 4, 3)) == [Declaration("a.py", 1, 4, "f")]


def test_the_command_line_does_not_grow_with_the_project(tmp_path, monkeypatch):
    lines = []

    def start(command, **options):
        lines.append(sum(len(part) + 1 for part in command))
        raise OSError

    monkeypatch.setattr("pipeline.languages.python_checker.native_program", lambda language: tmp_path / "pyrefly")
    monkeypatch.setattr("pipeline.languages.python_checker.subprocess.Popen", start)
    for number in (1, 30_000):
        assert ask(tmp_path, [f"folder{n}/a_module_with_a_name.py" for n in range(number)]) is None
    assert lines[0] == lines[1]


class _Again:
    """In place of a run of pyrefly: it writes the reports of an earlier one, each through ``part``."""

    def __init__(self, reports: dict[str, bytes], part: Callable[[str, bytes], bytes], ended: int) -> None:
        self.reports, self.part, self.returncode = reports, part, ended

    def __call__(self, command: list[str], **options: object) -> _Again:
        flag = next(part for part in command if part in ("--report-scip", "--report-pysa"))
        for name, report in self.reports.items():
            if name.startswith(flag):
                to = Path(command[command.index(flag) + 1] + name.removeprefix(flag))
                to.parent.mkdir(parents=True, exist_ok=True)
                to.write_bytes(self.part(name, report))
        return self

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode

    def kill(self) -> None: ...


@pytest.fixture(scope="module")
def reported(tmp_path_factory) -> tuple[Path, dict[str, bytes]]:
    """A small project, and pyrefly's reports for it: ``--report-scip`` is the names, ``--report-pysa/...`` each file of the calls.
    Only those of the project: it writes over 7,000 more, one for each module of Python's own library, and nobody reads them."""
    root, kept = tmp_path_factory.mktemp("reported"), dict[str, bytes]()
    (root / "lib.py").write_text(LIB)
    (root / "app.py").write_text("from lib import Cart\n\n\ndef use():\n    return Cart().total()\n")
    start = subprocess.Popen

    def run(command: list[str], **options: Any) -> subprocess.Popen[Any]:
        made = start(command, **options)
        made.wait()
        flag = next(part for part in command if part in ("--report-scip", "--report-pysa"))
        there = Path(command[command.index(flag) + 1])
        if flag == "--report-scip":
            kept[flag] = there.read_bytes()
            return made
        modules = json.loads((there / "pyrefly.pysa.json").read_bytes())["modules"].values()
        names = [module["info_filename"] for module in modules if "FileSystem" in module["source_path"]]
        for file in (
            "pyrefly.pysa.json",
            *(f"{folder}/{name}" for folder in ("definitions", "call_graphs", "type_of_expressions") for name in names),
        ):
            kept[f"{flag}/{file}"] = (there / file).read_bytes()
        return made

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("pipeline.languages.python_checker.subprocess.Popen", run)
        assert ask(root, ["app.py", "lib.py"]) is not None
    return root, kept


def _ask_with(root: Path, monkeypatch, again: _Again) -> PythonAnswers | None:
    monkeypatch.setattr("pipeline.languages.python_checker.subprocess.Popen", again)
    return ask(root, ["app.py", "lib.py"])


@needs_pyrefly
def test_an_index_that_ends_anywhere_is_no_index(monkeypatch, reported, caplog):
    """A program that is ended while it writes, or a full disk, leaves a part: links would go without a word."""
    root, reports = reported
    index = reports["--report-scip"]
    between, at = [0], 0  # after each document it is a whole message, with fewer files
    while at < len(index):
        _, at = _number(index, at)
        size, at = _number(index, at)
        at += size
        between.append(at)
    assert between.pop() == len(index) and len(between) > 2
    for end in sorted({*between, *range(0, len(index), 1 + len(index) // 60)}):
        caplog.clear()
        cut = _Again({**reports, "--report-scip": index[:end]}, lambda name, report: report, 1)
        assert _ask_with(root, monkeypatch, cut) is None, end
        assert "is not whole" in caplog.text
    assert _ask_with(root, monkeypatch, _Again(reports, lambda name, report: report, 1)) is not None


@needs_pyrefly
@pytest.mark.parametrize("which", ["/pyrefly.pysa.json", "/call_graphs/app", "/definitions/lib", "/type_of_expressions/app"])
def test_a_part_of_the_calls_is_no_report(monkeypatch, reported, caplog, which):
    root, reports = reported
    assert [name for name in reports if which in name]
    cut = _Again(reports, lambda name, report: report[: len(report) // 2] if which in name else report, 1)
    assert _ask_with(root, monkeypatch, cut) is None
    assert "is not whole" in caplog.text


@needs_pyrefly
def test_a_program_that_is_ended_from_outside_gave_no_report(monkeypatch, reported, caplog):
    root, reports = reported
    assert _ask_with(root, monkeypatch, _Again(reports, lambda name, report: report, -9)) is None
    assert "gave no report" in caplog.text


def test_without_the_program_nothing_changes(tmp_path, monkeypatch):
    monkeypatch.setattr("pipeline.languages.python_checker.native_program", lambda language: None)
    assert ask(tmp_path, ["app.py"]) is None


def test_an_index_of_another_form_is_told(tmp_path):
    with pytest.raises(ValueError, match="not a SCIP index"):
        _read(b"\x0d1234", tmp_path, _Modules([""], set()), {}, {})


@pytest.mark.parametrize("answered", [0, 1], ids=["at once", "at the second question"])
def test_an_update_without_an_answer_keeps_none_and_the_next_one_asks_for_all(tmp_path, monkeypatch, answered):
    root = tmp_path / "repo"
    graph = build_python_graph(root, {"lib.py": LIB, "app.py": APP, "other.py": "import lib\n"}, dead_code=False)

    def says(root: Path, files: set[str], project: object = ()) -> PythonAnswers:
        """What a file declares is its text, and where its names lead is the text of lib.py."""
        return PythonAnswers(digests={path: ((root / path).read_text(), (root / "lib.py").read_text()) for path in files})

    monkeypatch.setattr("pipeline.languages.python_checker.ask", says)
    assert ask_project(graph, root) is not None
    (root / "lib.py").write_text(LIB.replace("Cart", "Crate"))  # the others can see that: they are asked, too
    left = iter([says] * answered)
    with monkeypatch.context() as patch:
        patch.setattr("pipeline.languages.python_checker.ask", lambda *args: next(left, lambda *args: None)(*args))
        assert ask_again(graph, root, {"lib.py"}) == (None, {"app.py", "other.py"})
    assert not graph.checked()
    answers, others = ask_again(graph, root, {"lib.py"})
    assert answers is not None and answers.digests.keys() == {"app.py", "lib.py", "other.py"} and others == {"app.py", "other.py"}
    assert ask_again(graph, root, {"lib.py"})[1] == set()


SHOP = {
    "shop/__init__.py": "",
    "shop/lib.py": LIB,
    "shop/make.py": "from shop.lib import Box, Cart\n\n\ndef make():\n    return Cart()\n",
    "shop/again.py": "from shop import make\n\n\ndef again():\n    return make.make()\n",
    "shop/far.py": "from shop.again import again\n\n\ndef use(x):\n    y = again()\n    y.total()\n",
    "shop/other.py": "from shop.lib import Cart\n\n\ndef other(c: Cart):\n    c.total()\n",
}


MADE_A_BOX = SHOP["shop/make.py"].replace("Cart()", "Box()")
BASE = "class Base:\n    def total(self): ...\n\n\n"
#: Histories of that shop, side by side, so that two updates show them all. Each edit: its files, None for one that goes, and what ``use`` in shop/far.py calls then: it reads
#: shop/lib.py through two other files.
EDITS: dict[str, list[tuple[str, dict[str, str | None], set[str]]]] = {
    "only a body": [
        ("a body", {"shop/make.py": SHOP["shop/make.py"].replace("    return", "    x = 1\n    return")}, {"again", "Cart.total"}),
    ],
    "what a function gives": [
        ("another result, seen two files on", {"shop/make.py": MADE_A_BOX}, {"again", "Box.total"}),
        ("lines above a definition", {"shop/lib.py": "import os\n\n\n" + LIB}, {"again", "Box.total"}),
    ],
    "what a class stands on": [
        (
            "a method goes to a base",
            {"shop/lib.py": BASE + "class Cart(Base): ...\n\n\nclass Box(Base): ...\n"},
            {"again", "Base.total"},
        ),
        (
            "another base",
            {"shop/lib.py": BASE + BASE.replace("Base", "Two") + "class Cart(Two): ...\n\n\nclass Box(Base): ...\n"},
            {"again", "Two.total"},
        ),
    ],
    "where a name comes from": [
        ("through another module", {"shop/again.py": "from shop.other import other as again\n"}, {"other"}),
        ("and back", {"shop/again.py": SHOP["shop/again.py"]}, {"again", "Cart.total"}),
    ],
    "a file": [
        ("a file goes", {"shop/make.py": None}, {"again"}),
        ("and comes back", {"shop/make.py": SHOP["shop/make.py"]}, {"again", "Cart.total"}),
    ],
}


def _sure_pairs(graph: KnowledgeGraph) -> set[tuple[str, str, float]]:
    return {(e.source_id, e.target_id, e.confidence) for e in graph.get_edges(edge_type=EdgeType.CALLS)}


STAR = "from ._core import *\n"
AGAIN = {
    "something else": (STAR + "\nfetch = len\n", {"pkg/__init__.py:fetch:Constant"}),
    "made with the old one": (STAR + "from functools import cache\n\nfetch = cache(fetch)\n", {"pkg/_core.py:fetch:Function"}),
    "where the star is not there": (
        "try:\n    from ._core import *\nexcept ImportError:\n    fetch = None\n",
        {"pkg/_core.py:fetch:Function"},
    ),
    "before the star": ("fetch = len\n" + STAR, {"pkg/_core.py:fetch:Function"}),
    "only its type": (STAR + "from typing import Any\n\nfetch: Any\n", {"pkg/_core.py:fetch:Function"}),
}


@pytest.fixture(scope="module")
def bound_again(tmp_path_factory) -> KnowledgeGraph:
    """One build for all of `AGAIN`, each in a package of its own that is used in both ways."""
    files = {}
    for n, (init, _) in enumerate(AGAIN.values()):
        files |= {f"pkg{n}/__init__.py": init, f"pkg{n}/_core.py": "def fetch():\n    return 1\n"}
        files[f"dotted{n}.py"] = f"import pkg{n}\n\n\ndef use():\n    pkg{n}.fetch()\n"
        files[f"named{n}.py"] = f"from pkg{n} import fetch\n\n\ndef use():\n    fetch()\n"
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("CODE_INTEL_CHECKER", "1")
        return build_python_graph(tmp_path_factory.mktemp("again") / "repo", files)


@needs_pyrefly
@pytest.mark.parametrize("name", AGAIN)
def test_a_name_that_is_bound_again_after_a_star_import(bound_again, name):
    """pyrefly names the star's definition in each of them; Python calls what the last statement binds."""
    n, called = list(AGAIN).index(name), {target.replace("pkg", f"pkg{list(AGAIN).index(name)}") for target in AGAIN[name][1]}
    for file in (f"dotted{n}.py", f"named{n}.py"):
        assert {e.target_id for e in bound_again.get_edges(EdgeType.CALLS, source_id=f"{file}:use:Function")} == called, file


HELD = "class Box: ...\n\n\nclass Maker:\n    box_class = Box\n\n    def make(self):\n        return self.box_class()\n"


STAR_SHOP = {
    "pkg/__init__.py": STAR,
    "pkg/_core.py": "def fetch(): ...\n",
    "app_pkg.py": "from pkg import fetch\n\n\ndef use():\n    fetch()\n",
}
#: What pyrefly says of the call is the same all along; the module between says which statement counts.
STAR_EDITS = [
    ("something else", "before the star"),
    ("made with the old one", "something else"),
    ("something else", "made with the old one"),
]


def _own(n: int, text: str) -> str:
    """A history's text with names that no other one has: an update reads every file again that uses a name which changed, in
    whatever package, so a name in common would hide that the checker's answer was not followed."""
    return re.sub(r"\b(shop|make|again|other|total|Cart|Box|Base|Two|pkg|app_pkg|_core|fetch)\b", rf"\g<0>{n}", text)


@needs_pyrefly
def test_an_update_gives_the_links_a_full_build_does(tmp_path, monkeypatch):
    """All histories in one repository, each in packages of its own that no other one imports, with names of its own."""
    monkeypatch.setenv("CODE_INTEL_CHECKER", "1")
    files, steps = dict[str, str](), [dict[str, str | None](), dict[str, str | None]()]
    expected: list[dict[str, set[str]]] = [{}, {}]
    for n, history in enumerate(EDITS.values()):
        files |= {_own(n, path): _own(n, text) for path, text in SHOP.items()}
        for step, calls, (_, changes, called) in zip(steps, expected, history, strict=False):
            step |= {_own(n, path): text and _own(n, text) for path, text in changes.items()}
            calls[_own(n, "shop/far.py")] = {_own(n, name) for name in called}
    for n, history in enumerate(STAR_EDITS):
        files |= {_own(n, path): _own(n, text) for path, text in STAR_SHOP.items()}
        for step, calls, name in zip(steps, expected, history, strict=True):
            init, called = AGAIN[name]
            step[_own(n, "pkg/__init__.py")] = _own(n, init)
            calls[_own(n, "app_pkg.py")] = {_own(n, target.split(":")[1]) for target in called}

    def edit(changes: dict[str, str | None]) -> Callable[[Repo], None]:
        def apply(repo: Repo) -> None:
            for path, text in changes.items():
                repo.write(path, text) if text is not None else (repo.path / path).unlink()

        return apply

    done = run_replay(tmp_path, [("first", edit(steps[0])), ("second", edit(steps[1]))], initial_files=files)
    for step, calls in zip(done, expected, strict=True):
        assert step.incremental_path_taken, step.name
        assert _sure_pairs(step.incremental) == _sure_pairs(step.full), step.name
        for file, called in calls.items():
            links = step.full.get_edges(EdgeType.CALLS, source_id=f"{file}:use:Function")
            assert {e.target_id.split(":")[1] for e in links} == called, (step.name, file)


@needs_pyrefly
def test_a_class_that_an_attribute_holds_is_linked_once_with_its_reason(tmp_path, monkeypatch):
    """The class is what a subclass may set anew, so the checker's answer is one of those that may be built."""
    monkeypatch.setenv("CODE_INTEL_CHECKER", "1")
    graph = build_python_graph(tmp_path, {"boxes.py": HELD})
    edges = graph.get_edges(EdgeType.CALLS, source_id="boxes.py:Maker.make:Method")
    assert [(e.target_id, e.confidence, e.metadata["resolution_tier"]) for e in edges] == [("boxes.py:Box:Class", 0.6, "override_dispatch")]


def test_through_a_variable_it_is_asked_about_the_value_and_the_link_has_the_place_of_the_call(tmp_path):
    app = 'from lib import Cart\n\n\ndef use(x):\n    run = x.total\n    "é"; return run()\n'
    graph = build_python_graph(tmp_path / "repo", {"lib.py": LIB, "app.py": app}, dead_code=False)
    graph.remove_edges(list(graph.get_edges(edge_type=EdgeType.CALLS)))
    trace_calls(graph, SymbolTable(), tmp_path / "repo", answers=Answers({("app.py", 5, 12): [BOX_TOTAL]}))
    [link] = graph.get_edges(edge_type=EdgeType.CALLS)
    assert link.target_id == "lib.py:Box.total:Method" and link.metadata is not None
    assert (link.metadata["via_alias"], link.metadata["call_at"]) == ("run", [6, 16])


KILLED = """
import os, signal, subprocess, sys
from pathlib import Path
from pipeline.languages import python_checker
start = subprocess.Popen
def stopped(*args, **kwargs):
    child = start([sys.executable, "-c", "import time; time.sleep(60)"], **{**kwargs, "env": None})
    Path(sys.argv[2], "child").write_text(str(child.pid))
    os.kill(os.getpid(), getattr(signal, sys.argv[1]))
    return child
python_checker.subprocess.Popen = stopped
python_checker.ask(Path(sys.argv[2]), ["app.py"])
"""


@needs_pyrefly
def test_a_build_that_is_stopped_leaves_nothing_of_the_checker(tmp_path):
    """The stop comes when a run of it has started and is not noted yet. After a kill at once the next run clears the folder."""
    (tmp_path / "app.py").write_text("x = 1\n")
    (temp := tmp_path / "temp").mkdir()
    env = {**os.environ, "TMPDIR": str(temp), "PYTHONPATH": os.pathsep.join(sys.path)}

    def stop(how: str) -> tuple[int, int]:
        done = subprocess.run([sys.executable, "-c", KILLED, how, str(tmp_path)], env=env, check=False, capture_output=True, timeout=60)
        return done.returncode, int((tmp_path / "child").read_text())

    def left() -> list[Path]:
        return list(temp.iterdir())

    code, child = stop("SIGTERM")
    assert (code, left()) == (128 + signal.SIGTERM, [])
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)
    _, child = stop("SIGKILL")
    os.kill(child, signal.SIGKILL)  # nobody can end it for a process that is killed; the checker's own run ends by itself
    (folder,) = left()
    os.utime(folder, (0, 0))  # an hour later
    stop("SIGTERM")
    assert left() == []


def test_what_it_says_of_one_value_does_not_decide_for_a_variable_that_can_hold_another(tmp_path):
    app = "from lib import Cart\n\n\ndef use(x, y, some):\n    run = x.total\n    if some:\n        run = y.total\n    return run()\n"
    said = Answers({("app.py", 5, 12): [TOTAL], ("app.py", 7, 16): [BOX_TOTAL]})
    assert _calls(tmp_path / "repo", said, app) == {"Cart.total": MAY_RUN, "Box.total": MAY_RUN}
    known = "from lib import Cart\n\n\ndef use(x, run=None):\n    if run is None:\n        run = x.total\n    return run()\n"
    assert _calls(tmp_path / "given", Answers({("app.py", 6, 16): [TOTAL]}), known) == {"Cart.total": MAY_RUN}  # or what is handed in


BOTH = "x: Cart | Box, a, s: str"


@pytest.mark.parametrize(
    ("body", "links"),
    [
        ("match x:\n        case Box(): return\n    x.total()", {"Cart.total": 1.0}),
        ("if not isinstance(x, Cart): x = Cart()\n    x.total()", {"Cart.total": 1.0}),
        ("assert isinstance(x, Box); x = Cart()\n    x.total()", {"Cart.total": 1.0}),
        ("isinstance(x, Box) or x.total()", {"Cart.total": 1.0}),
        ("((not a) or x).total()", {"Cart.total": 1.0}),
        ("(a or Cart()).total()", {"Cart.total": MAY_RUN}),  # nobody knows a, the checker neither
        ("y = a if s else Cart()\n    y.total()", {"Cart.total": MAY_RUN}),
    ],
)
def test_of_several_types_that_are_known_it_decides(tmp_path, body, links):
    app = f"from lib import Box, Cart\n\n\ndef use({BOTH}):\n    {body}\n"
    line = next(n for n, text in enumerate(app.splitlines(), 1) if ".total()" in text)
    said = Answers({("app.py", line, app.splitlines()[line - 1].index("total")): [TOTAL]})
    found = _calls(tmp_path / "repo", said, app)
    assert {name: confidence for name, confidence in found.items() if name.endswith(".total")} == links
