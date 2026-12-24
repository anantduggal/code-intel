"""Which files hold tests, by the project's own settings for pytest."""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import run_replay
from code_intel.tests.graph_fixture import build_python_graph
from pipeline import package_names

CHECK = "def test_total():\n    assert True\n"
FILES = {"shop/cart.py": "def total():\n    return 1\n", "checks/python/cart.py": CHECK, "checks/helper.py": "def helper(): ...\n"}
#: A file whose name and folder say nothing, with what pytest takes from it by its own names and what it does not
MIXED = (
    "def total():\n    return 1\n\n\ndef test_total():\n    def one(): ...\n\n\ndef check_total(): ...\n\n\n"
    "class TestCart:\n    def test_add(self): ...\n\n    def helper(self): ...\n\n\nclass Cart:\n    def test_drive(self): ...\n"
)
CHECKS = {"checks/python/cart.py"}
SETTINGS = {
    "a pattern with a folder": (
        "pyproject.toml",
        '[tool.pytest.ini_options]\npython_files = ["test_*.py", "checks/python/*.py"]\n',
        CHECKS,
    ),
    "pytest's own table": ("pyproject.toml", '[tool.pytest]\npython_files = ["checks/python/*.py"]\n', CHECKS),
    "as one text": ("pyproject.toml", '[tool.pytest.ini_options]\npython_files = "test_*.py checks/python/*.py"\n', CHECKS),
    "pytest.ini": ("pytest.ini", "[pytest]\npython_files =\n    test_*.py\n    checks/python/*.py\n", CHECKS),
    "tox.ini": ("tox.ini", "[pytest]\npython_files = checks/python/*.py\n", CHECKS),
    "setup.cfg": ("setup.cfg", "[tool:pytest]\npython_files = checks/python/*.py\n", CHECKS),
    "a name for some files of a folder": (
        "pytest.ini",
        "[pytest]\ntestpaths = checks\npython_files = cart.py helper*.py\n",
        CHECKS,  # pytest collects nothing in checks/helper.py
    ),
    "a name inside a folder": ("pytest.ini", "[pytest]\ntestpaths = checks\npython_files = cart.py\n", CHECKS),
    "no pattern": ("pytest.ini", "[pytest]\ntestpaths = checks\n", set()),
    "another tool's": ("setup.cfg", "[flake8]\npython_files = checks/python/*.py\n", set()),
    "a file that cannot be read": ("pyproject.toml", "[tool.pytest\n", set()),
}


def _tests(graph: KnowledgeGraph) -> set[str]:
    return {node.file_path for node in graph.iter_nodes() if node.kind == "Function" and node.is_test}


def _projects(ways: Iterable[dict[str, str]]) -> dict[str, str]:
    """One repository with a project in a folder of its own for each way: the nearest settings above a file count."""
    return {f"way{n}/{path}": text for n, files in enumerate(ways) for path, text in files.items()}


def _of_way(paths: Iterable[str], n: int) -> set[str]:
    return {path.removeprefix(f"way{n}/") for path in paths if path.startswith(f"way{n}/")}


def test_the_files_that_pytest_reads(tmp_path: Path) -> None:
    found = _tests(build_python_graph(tmp_path, _projects({**FILES, name: text} for name, text, _ in SETTINGS.values()), dead_code=False))
    assert {way: _of_way(found, n) for n, way in enumerate(SETTINGS)} == {way: tests for way, (*_, tests) in SETTINGS.items()}


WHOLE = {
    "nothing that pytest collects": ("ab_tests.py", "def variant_of(): ...\n\n\nclass Variant:\n    def test_of(self): ...\n", set()),
    "a test and what it uses": ("tests.py", "def helper(): ...\n\n\n@mark\ndef test_main(): helper()\n", {"helper", "test_main"}),
    "a class of unittest": (
        "cart_tests.py",
        "from django.test import TestCase\n\n\ndef made(): ...\n\n\nclass CartTests(TestCase):\n    def test_add(self): ...\n",
        {"made", "CartTests", "test_add"},
    ),
}


def test_a_file_that_a_pattern_names_is_test_code_where_pytest_collects_something(tmp_path: Path) -> None:
    """``ab_tests.py`` may be a module of the program, though ``*_tests.py`` names it."""
    files = {name: text for name, text, _ in WHOLE.values()}
    settings = "[pytest]\npython_files = tests.py test_*.py *_tests.py\n"
    graph = build_python_graph(tmp_path, {**files, "pytest.ini": settings}, dead_code=False)
    found = {way: {n.name for n in graph.iter_nodes() if n.is_test and n.file_path == name} for way, (name, *_) in WHOLE.items()}
    assert found == {way: tests for way, (*_, tests) in WHOLE.items()}


def test_a_place_with_many_wildcards_is_looked_for_once() -> None:
    folders = ("deep",) * 40
    assert package_names._found_by(("**",) * 40 + ("*.py",), (*folders, "cart.py")) == {0}
    assert package_names._found_by(("**", "none"), (*folders, "cart.py")) == set()


EACH_FILE = {
    "no other setting": ("python_files = *.py\n", {"test_total", "one", "TestCart", "test_add", "helper"}),
    "a pattern with folders": ("python_files = **/*.py\n", {"test_total", "one", "TestCart", "test_add", "helper"}),
    "beside a usual one": ("python_files = test_*.py *.py\n", {"test_total", "one", "TestCart", "test_add", "helper"}),
    "names of its own": (
        "python_files = *.py\npython_functions = check_ *_drive\npython_classes = *art\n",
        {"check_total", "TestCart", "test_add", "helper", "Cart", "test_drive"},
    ),
    "the folder": ("python_files = *.py\ntestpaths = shop\n", {"test_total", "one", "TestCart", "test_add", "helper"}),
    "another folder": ("python_files = *.py\ntestpaths = checks\n", set()),
}


def test_where_pytest_reads_each_file_the_names_in_it_say_what_a_test_is(tmp_path: Path) -> None:
    """``python_files = *.py``: the code of the project itself is no test for that."""
    ways = ({"shop/cart.py": MIXED, "checks/none.py": "", "pytest.ini": f"[pytest]\n{settings}"} for settings, _ in EACH_FILE.values())
    nodes = [node for node in build_python_graph(tmp_path, _projects(ways), dead_code=False).iter_nodes() if node.is_test]
    assert {way: {node.name for node in nodes if node.file_path.startswith(f"way{n}/")} for n, way in enumerate(EACH_FILE)} == {
        way: tests for way, (_, tests) in EACH_FILE.items()
    }
    for (settings, tests), collected in zip(EACH_FILE.values(), _collected(tmp_path, len(EACH_FILE)), strict=True):
        ran = {each.rsplit("::", 1)[-1] for each in collected if each.startswith("shop/cart.py::")}
        assert ran == {
            name for name in ("test_total", "check_total", "test_add", "test_drive") if name in tests and _collects(settings, name)
        }


def _collects(settings: str, name: str) -> bool:
    """Whether the name of the function is one that these settings ask for: a method beside it in a test class is not run itself."""
    return name.startswith("check_") or name.endswith("_drive") if "python_functions" in settings else name.startswith("test")


TREE = {
    "checks/python/cart.py": "def test_total(): ...\n",
    "checks/python/deep/cart.py": "def test_deep(): ...\n",
    "checks/helper.py": "def test_help(): ...\n",
    "shop/cart.py": "def test_shop(): ...\n",
}
PLACES = [
    "checks", "checks/", "./checks", ".", "./", "checks/../shop", "checks/python/cart.py", "./checks/helper.py", "checks/*", "checks/*/*.py", "c?ec[k-l]s", "**",
    "**/python", "checks/**", "**/deep/cart.py", "*/helper.py", "shop checks/python/deep", "nothing", "nothing/*", "nothing shop", "[!s]*",
]  # fmt: skip


#: A file that ``python_files`` does not name is read where it is named itself; then patterns with a folder, and one that takes each file
NAMED = [(place, "other.py") for place in ("checks/python/cart.py", "./checks/helper.py", "checks/*", "checks/**", "checks", "nothing")]
PATTERNS = [("checks", "./checks/*.py"), ("checks", "checks/*.py"), (".", "*.py"), ("./checks", "*.py"), ("nothing", "test_*.py *art.py")]


def test_a_place_in_testpaths_is_what_pytest_finds_there(tmp_path: Path) -> None:
    ways = [*((place, "cart.py") for place in PLACES), *NAMED, *PATTERNS]
    settings = (f"[pytest]\ntestpaths = {places}\npython_files = {pattern}\n" for places, pattern in ways)
    graph = build_python_graph(
        tmp_path, _projects({**TREE, ".pytest.ini": each} for each in settings), dead_code=False
    )  # no wildcard finds it
    tests = [f"{node.file_path}::{node.name}" for node in graph.iter_nodes() if node.kind == "Function" and node.is_test]
    collected = dict(zip(ways, _collected(tmp_path, len(ways)), strict=True))
    assert {way: _of_way(tests, n) for n, way in enumerate(ways)} == collected


#: Run in one process of its own: what pytest collects in each folder that it is given.
COLLECT = """import os, sys, pytest
class Seen:
    ids = ()
    def pytest_collection_modifyitems(self, items): self.ids = [item.nodeid for item in items]
for folder in sys.argv[1:]:
    os.chdir(folder)
    pytest.main(["--collect-only", "-qq", "-p", "no:cacheprovider", "--import-mode=importlib"], plugins=[seen := Seen()])
    print("\\nCOLLECTED", *seen.ids)
"""


def _collected(repo: Path, ways: int) -> list[set[str]]:
    command = [sys.executable, "-P", "-c", COLLECT, *(str(repo / f"way{n}") for n in range(ways))]
    said = subprocess.run(command, cwd=repo, capture_output=True, text=True).stdout
    return [set(line.split()[1:]) for line in said.splitlines() if line.startswith("COLLECTED")]


def test_the_first_and_the_last_file_in_a_place_of_testpaths(tmp_path: Path) -> None:
    """Where there is nothing in ``testpaths``, pytest looks everywhere: a file that comes there changes what the others are."""
    first = {"shop/cart.py": MIXED, "pytest.ini": "[pytest]\ntestpaths = checks\npython_files = cart.py\n"}
    beside = {f"beside{n}.py": f"N = {n}\n" for n in range(9)}
    steps = [
        ("the first", lambda repo: repo.write("checks/cart.py", CHECK)),
        ("one more", lambda repo: repo.write("checks/more/cart.py", CHECK)),
        ("none again", lambda repo: shutil.rmtree(repo.path / "checks")),
    ]
    done = run_replay(tmp_path, steps, initial_files={**first, **beside})
    assert [_tests(step.incremental) for step in done] == [{"checks/cart.py"}, {"checks/cart.py", "checks/more/cart.py"}, {"shop/cart.py"}]
    assert [step.name for step in done if step.db_diff] == []


def test_the_nearest_settings_count(tmp_path: Path) -> None:
    """As pytest reads those of the first folder above that has any."""
    inner = {f"app/{path}": text for path, text in FILES.items()}
    files = {**inner, "pytest.ini": "[pytest]\npython_files = cart.py\n", "app/pytest.ini": "[pytest]\npython_files = checks/python/*.py\n"}
    assert _tests(build_python_graph(tmp_path, files, dead_code=False)) == {"app/checks/python/cart.py"}


def test_a_test_in_such_a_file_is_alive(tmp_path: Path) -> None:
    name, text, _ = SETTINGS["pytest.ini"]
    files = {**FILES, "checks/python/cart.py": CHECK}
    said = {}
    for number, each in enumerate((files, {**files, name: text})):
        graph = build_python_graph(tmp_path / str(number), each)
        node = graph.get_node("checks/python/cart.py:test_total:Function")
        assert node is not None and node.metadata is not None
        said[number] = node.metadata["dead_status"]
    assert said == {0: "dead", 1: "alive"}


def test_an_edit_of_the_settings_reaches_files_that_did_not_change(tmp_path: Path) -> None:
    name, text, tests = SETTINGS["pytest.ini"]
    beside = {f"beside{n}.py": f"N = {n}\n" for n in range(9)}
    own = "[pytest]\npython_files = *.py\npython_functions = "
    steps = [
        ("the settings come", name, text, tests),
        ("they name no such file any more", name, "[pytest]\n", set()),
        ("they take each file", name, own + "test\n", {"checks/python/cart.py"}),
        ("they look for another name", name, own + "total\n", {"shop/cart.py"}),
        ("they go", name, None, set()),
    ]
    edits = [
        (step, lambda repo, at=at, new=new: repo.write(at, new) if new is not None else (repo.path / at).unlink())
        for step, at, new, _ in steps
    ]
    done = run_replay(tmp_path, edits, initial_files={**FILES, **beside})
    assert [_tests(step.incremental) for step in done] == [found for *_, found in steps]
    assert [step.name for step in done if step.db_diff] == []
