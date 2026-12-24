"""Calls into a Python file that is loaded by its path: a command without an ending, a script that no import names."""

import cProfile
import pstats
import subprocess
import warnings
from pathlib import Path

import pytest

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge
from code_intel.tests.differential import build, load, stored_db_diff
from code_intel.tests.graph_fixture import _GIT_ENV, build_graph, call_edge, call_pairs, write_repo
from pipeline.invariants import strict_violations
from pipeline.loads_by_path import link_loads

SHIP = "#!/usr/bin/env python3\ndef deliver(order):\n    return order\n\n\ndef pack(order):\n    return order\n"
TOP = "import importlib.machinery\nimport importlib.util\nimport os\nimport runpy\nfrom pathlib import Path\n\n"
HARNESS = TOP + 'REPO = Path(__file__).resolve().parent.parent\nTOOL = Path(os.environ.get("SHIP", REPO / "bin/ship")).resolve()\n'
DELIVER = "bin/ship:deliver:Function"


@pytest.mark.parametrize(
    "test",
    {
        "run_path": 'def test_it():\n    tool = runpy.run_path(str(TOOL))\n    tool["deliver"](1)\n',
        "what it returns, at once": 'def test_it():\n    runpy.run_path(str(TOOL))["deliver"](1)\n',
        "the names around a function": 'def test_it():\n    names = runpy.run_path(str(TOOL))["pack"].__globals__\n    names["deliver"](1)\n',
        "a loader": 'def test_it():\n    loader = importlib.machinery.SourceFileLoader("ship", str(TOOL))\n'
        '    tool = importlib.util.module_from_spec(importlib.util.spec_from_loader("ship", loader))\n'
        "    loader.exec_module(tool)\n    tool.deliver(1)\n",
        "a spec": 'def load():\n    spec = importlib.util.spec_from_file_location("ship", TOOL)\n'
        "    tool = importlib.util.module_from_spec(spec)\n    spec.loader.exec_module(tool)\n    return tool\n\n\n"
        "def test_it():\n    load().deliver(1)\n",
        "a fixture": "import pytest\n\n\n@pytest.fixture\ndef tool():\n    return runpy.run_path(str(TOOL))\n\n\n"
        'def test_it(tool):\n    tool["deliver"](1)\n',
        "an attribute": "class TestIt:\n    def setUp(self):\n        self.tool = runpy.run_path(str(TOOL))\n\n"
        '    def test_it(self):\n        self.tool["deliver"](1)\n',
    }.items(),
    ids=lambda case: case[0],
)
def test_a_call_into_a_file_that_is_loaded_by_its_path(tmp_path: Path, test: tuple[str, str]) -> None:
    text = f"{TOP}from harness import TOOL\n\n\n{test[1]}"
    graph = build_graph(tmp_path, {"bin/ship": SHIP, "tests/harness.py": HARNESS, "tests/test_ship.py": text})
    caller = "tests/test_ship.py:TestIt.test_it:Method" if "class TestIt" in text else "tests/test_ship.py:test_it:Function"
    assert (caller, DELIVER) in call_pairs(graph)
    edge = call_edge(graph, caller, DELIVER)
    assert edge is not None and edge.confidence >= 0.9 and edge.metadata["call_line"] == text[: text.index("deliver")].count("\n") + 1


A, B = '    tool = runpy.run_path(str(REPO / "scripts/a.py"))\n', '    tool = runpy.run_path(str(REPO / "scripts/b.py"))\n'
RUN = '    tool["run"]()\n'
LOADED = "def load(path):\n    return runpy.run_path(str(path))\n\n\n"


def _inner(text: str) -> str:
    return "".join(f"    {line}\n" for line in text.splitlines())


@pytest.mark.parametrize(
    ("test", "links"),
    [
        pytest.param(f"def test_a():\n{A}{RUN}{B}{RUN}", {"test_a": "ab"}, id="one name in turns"),
        pytest.param(f"def test_a():\n{A}{RUN}\n\ndef test_b():\n{B}{RUN}", {"test_a": "a", "test_b": "b"}, id="one name in two functions"),
        pytest.param(
            "".join(
                f"class Test{x.upper()}:\n    def load(self):\n{_inner(text)}        return tool\n\n"
                f'    def test_{x}(self):\n        self.load()["run"]()\n\n\n'
                for x, text in (("a", A), ("b", B))
            ),
            {"TestA.test_a": "a", "TestB.test_b": "b"},
            id="methods of one name",
        ),
        pytest.param(
            "import pytest\n\n\n"
            + "".join(
                f"class Test{x.upper()}:\n    @pytest.fixture\n    def tool(self):\n{_inner(text)}        return tool\n\n"
                f"    def test_{x}(self, tool):\n{_inner(RUN)}\n\n"
                for x, text in (("a", A), ("b", B))
            ),
            {"TestA.test_a": "a", "TestB.test_b": "b"},
            id="fixtures of one name",
        ),
        pytest.param(
            f'path = REPO / "scripts/a.py"\n\n\n{LOADED}def test_b():\n    load(REPO / "scripts/b.py")["run"]()\n',
            {"test_b": "b"},
            id="a parameter hides a name of the file",
        ),
        pytest.param(
            f'{LOADED}def test_a():\n    load(REPO / "scripts/a.py")["run"]()\n    load(path=REPO / "scripts/b.py")["run"]()\n',
            {"test_a": "ab"},
            id="one function for both",
        ),
        pytest.param(
            f"def test_a():\n    global tool\n{A}{RUN}\n\ntool = {{}}\n",
            {"test_a": "a"},
            id="a name of the file that the function has just set",
        ),
        pytest.param(
            f"class TestA:\n    tool: dict\n    other = None\n\n    def setUp(self):\n{_inner(A)}        self.tool = self.other = tool\n\n"
            '    def test_a(self):\n        self.tool["run"]()\n        self.other["run"]()\n',
            {"TestA.test_a": "a"},
            id="an attribute that is None or a type until then",
        ),
        pytest.param(
            f"class Base:\n    def setUp(self):\n{_inner(A)}        self.tool = tool\n\n\n"
            'class TestA(Base):\n    def test_a(self):\n        self.tool["run"]()\n',
            {"TestA.test_a": "a"},
            id="an attribute of a class above",
        ),
        pytest.param(
            f'def test_a():\n    run = runpy.run_path(str(REPO / "scripts/a.py"))["run"]\n    run()\n{B}    tool = {{}}\n{RUN}',
            {"test_a": "a"},
            id="the function by a name, and a name that holds nothing more",
        ),
    ],
)
def test_a_link_goes_to_the_file_that_is_held_at_that_place(tmp_path: Path, test: str, links: dict[str, str]) -> None:
    graph = _two_scripts(tmp_path, test)
    found = {(e.source_id.split(":")[1], e.target_id.split(":")[0]): e.confidence for e in _into_scripts(graph)}
    assert found == {(caller, f"scripts/{file}.py"): 0.9 for caller, files in links.items() for file in files}


@pytest.mark.parametrize(
    "test",
    [
        f"def test_it(which):\n    if which:\n    {A}    else:\n    {B}{RUN}",
        f"def test_it():\n{A}    for _ in range(2):\n    {RUN}    {B}",
        f"def load(which):\n{A}    if which:\n    {B}    return tool\n\n\ndef test_it():\n    load(1)['run']()\n",
    ],
    ids=["two branches", "the next round of a loop", "a function that gives either"],
)
def test_where_a_name_can_hold_two_files_no_link_is_certain(tmp_path: Path, test: str) -> None:
    graph = _two_scripts(tmp_path, test)
    assert {(e.target_id, e.confidence) for e in _into_scripts(graph)} == {(f"scripts/{x}.py:run:Function", MAY_RUN) for x in "ab"}


@pytest.mark.parametrize(
    "test",
    [
        f"def test_it(which):\n{A}    if which:\n        tool = which\n{RUN}",
        f"def mine(function):\n    return lambda: {{}}\n\n\n@mine\ndef load():\n{A}    return tool\n\n\ndef test_it():\n    load()['run']()\n",
    ],
    ids=["a branch that puts something else there", "a decorator that may replace the function"],
)
def test_what_may_be_something_else_gives_no_certain_link(tmp_path: Path, test: str) -> None:
    assert [(e.target_id, e.confidence) for e in _into_scripts(_two_scripts(tmp_path, test))] == [("scripts/a.py:run:Function", MAY_RUN)]


def test_a_slip_in_a_text_of_the_file_is_not_told_and_hides_no_link(tmp_path: Path) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        graph = _two_scripts(tmp_path, f'DIGITS = "\\d+"\n\n\ndef test_it():\n{A}{RUN}')
    assert [e.target_id for e in _into_scripts(graph)] == ["scripts/a.py:run:Function"]


def test_a_function_inside_another_is_not_the_one_of_the_file(tmp_path: Path) -> None:
    tool = "def retry():\n    def log():\n        return 1\n\n    return log\n\n\ndef log():\n    return 2\n"
    test = f'{TOP}def test_it():\n    runpy.run_path("bin/ship.py")["log"]()\n'
    graph = build_graph(tmp_path, {"bin/ship.py": tool, "tests/test_ship.py": test})
    assert ("tests/test_ship.py:test_it:Function", "bin/ship.py:log:Function") in call_pairs(graph)
    assert ("tests/test_ship.py:test_it:Function", "bin/ship.py:retry.log:Function") not in call_pairs(graph)


def test_the_work_grows_with_the_file_and_not_faster(tmp_path: Path) -> None:
    """Each test asked each function of its file whether it is the fixture."""
    head = f"{TOP}import pytest\n\n\n@pytest.fixture\ndef tool():\n    return runpy.run_path('bin/ship.py')\n\n\n"

    def steps(count: int) -> int:
        tests = "".join(f"def test_{n}(tool):\n    value = tool['deliver']({n})\n    assert value == {n}\n\n\n" for n in range(count))
        graph = build_graph(tmp_path / str(count), {"bin/ship.py": SHIP, "tests/test_ship.py": head + tests})
        watched = cProfile.Profile()
        with watched:
            link_loads(graph, tmp_path / str(count) / "repo", None, lambda _, name: graph.get_node(f"tests/test_ship.py:{name}:Function"))
        return pstats.Stats(watched).total_calls  # type: ignore[attr-defined]

    assert steps(200) < 2.5 * steps(100)


def _two_scripts(tmp_path: Path, test: str) -> KnowledgeGraph:
    scripts = {f"scripts/{x}.py": "def run():\n    return 1\n" for x in "ab"}
    text = f"{TOP}REPO = Path(__file__).resolve().parent.parent\n\n\n{test}"
    return build_graph(tmp_path, {**scripts, "tests/test_two.py": text})


def _into_scripts(graph: KnowledgeGraph) -> list[Edge]:
    return [edge for edge in graph.get_edges(EdgeType.CALLS) if edge.target_id.startswith("scripts/")]


@pytest.mark.parametrize(
    "path",
    [
        '"bin/ship.py"',
        'os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "ship.py")',
        'Path(__file__).parents[1] / "bin" / "ship.py"',
        'Path(__file__).parent.parent.joinpath("bin", f"{NAME}.py")',
        'Path(__file__).parent.with_name("bin") / "ship.py"',
    ],
)
def test_each_way_to_write_the_path_of_a_file_with_an_ending(tmp_path: Path, path: str) -> None:
    text = f'{TOP}NAME = "ship"\n\n\ndef test_it():\n    runpy.run_path({path})["deliver"](1)\n'
    graph = build_graph(tmp_path, {"bin/ship.py": SHIP, "tests/test_ship.py": text})
    assert ("tests/test_ship.py:test_it:Function", "bin/ship.py:deliver:Function") in call_pairs(graph)


@pytest.mark.parametrize(
    "line",
    [
        'runpy.run_path(sys.argv[1])["deliver"](1)',  # only the running program knows it
        'run_path(str(Path(__file__).parent.parent / "bin/ship"))["deliver"](1)',  # a function of the file itself
        'runpy.run_path(str(Path(__file__).parent.parent.parent / "bin/ship"))["deliver"](1)',  # outside the repository
        'runpy.run_path(os.path.join(os.path.dirname(__file__), "..", "..", "bin", "ship"))["deliver"](1)',
        'runpy.run_path("/bin/ship")["deliver"](1)',  # a file of the machine
        'runpy.run_path(str(Path(__file__).parent.parent / "bin/ship"))["gone"](1)',
    ],
)
def test_what_leads_nowhere_gives_no_link(tmp_path: Path, line: str) -> None:
    text = f"import sys\n{TOP}\ndef run_path(path):\n    return {{}}\n\n\ndef test_it():\n    {line}\n"
    graph = build_graph(tmp_path, {"bin/ship": SHIP, "tests/test_ship.py": text})
    assert not {pair for pair in call_pairs(graph) if pair[1].startswith("bin/ship")}


@pytest.mark.parametrize("line", ['runpy.run_path(str(TOOL))["{}"](1)', 'tool = runpy.run_path(str(TOOL))\n    tool["{}"](1)'])
def test_an_update_follows_the_loaded_file(tmp_path: Path, line: str) -> None:
    test = f"{TOP}from harness import TOOL\n\n\ndef test_it():\n    {line.format('deliver')}\n    {line.format('later')}\n"
    others = {f"lib/part{n}.py": f"def part{n}():\n    return {n}\n" for n in range(12)}
    repo = write_repo(tmp_path / "repo", {"bin/ship": SHIP, "tests/harness.py": HARNESS, "tests/test_ship.py": test, **others})
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "one"], cwd=repo, check=True, env=_GIT_ENV
    )
    db = tmp_path / "out" / "graph.db"
    build(repo, db, incremental=False)
    steps = [
        ("bin/ship", SHIP.replace("deliver", "send"), False),
        ("lib/part1.py", "def other():\n    return 1\n", False),  # so that no step is a state that was there before
        ("bin/ship", SHIP, True),
        ("bin/ship", SHIP + "\n\ndef later(order):\n    return order\n", True),
        ("bin/ship", None, False),
        ("lib/part2.py", "def other():\n    return 2\n", False),
        ("bin/ship", SHIP, True),
        ("tests/harness.py", HARNESS.replace("bin/ship", "bin/other"), False),
        ("tests/harness.py", HARNESS, True),
    ]
    for path, text, linked in steps:
        (repo / path).write_text(text) if text is not None else (repo / path).unlink()
        assert "Incremental build complete" in build(repo, db, incremental=True)
        full = tmp_path / "full" / "graph.db"
        build(repo, full, incremental=False)
        updated = load(db)
        assert strict_violations(updated, load(full)) == []
        assert stored_db_diff(db, full) == ""
        assert (("tests/test_ship.py:test_it:Function", DELIVER) in call_pairs(updated)) == linked
        later = ("tests/test_ship.py:test_it:Function", "bin/ship:later:Function") in call_pairs(updated)
        assert later == ("def later" in (text or ""))
