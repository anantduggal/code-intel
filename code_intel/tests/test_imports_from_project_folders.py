"""``from shop.tax import tool`` finds ``shop`` where the repository's projects install it from: their own folder, its
``src``, or a folder their settings name. In any other folder it only may be the one."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph

TOOL = "def tool(): ...\n"
USE = "from shop.tax import tool\n\n\ndef use():\n    tool()\n"


def _tools(root: Path, files: dict[str, str], user: str) -> dict[str, float]:
    graph = build_python_graph(root, files, dead_code=False)
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id=f"{user}:use:Function")
    return {e.target_id.split(":")[0]: e.confidence for e in calls if e.target_id.endswith(":tool:Function")}


def _shop(folder: str) -> dict[str, str]:
    return {f"{folder}/shop/__init__.py": "", f"{folder}/shop/tax.py": TOOL}


@pytest.mark.parametrize(
    "settings",
    [
        {"pyproject.toml": '[tool.setuptools.packages.find]\nwhere = ["python"]\n'},
        {"pyproject.toml": '[tool.setuptools.package-dir]\n"" = "python"\n'},
        {"pyproject.toml": '[tool.hatch.build.targets.wheel]\npackages = ["python/shop"]\n'},
        {"pyproject.toml": '[[tool.poetry.packages]]\ninclude = "shop"\nfrom = "python"\n'},
        {"pyproject.toml": '[tool.maturin]\npython-source = "python"\n'},
        {"pyproject.toml": '[tool.pytest.ini_options]\npythonpath = ["./python/"]\n'},
        {"pytest.ini": "[pytest]\npythonpath = . python\n"},
        {"setup.cfg": "[options]\npackage_dir =\n    = python\n"},
        {"setup.py": 'from setuptools import find_packages, setup\nsetup(packages=find_packages("python"))\n'},
        {"setup.py": 'import setuptools\nROOT = "python"\nsetuptools.setup(package_dir={"": ROOT})\n'},
        {"setup.py": 'from setuptools import find_packages, setup\nsetup(packages=find_packages(where="python"))\n'},
        {"setup.py": 'from setuptools import setup\nsetup(package_dir={"shop": "python/shop"})\n'},
        {"setup.cfg": "[options.packages.find]\nwhere = python\n"},
        {"setup.cfg": "[tool:pytest]\npythonpath = python\n"},
        {"tox.ini": "[pytest]\npythonpath = python\n"},
        {"pytest.toml": '[pytest]\npythonpath = ["python"]\n'},
        {"pyproject.toml": '[tool.pytest]\npythonpath = ["python"]\n'},
        {"pyproject.toml": '[tool.hatch.build]\ndev-mode-dirs = ["python"]\n'},
        {"pyproject.toml": '[tool.hatch.build.targets.wheel]\nsources = ["python"]\n'},
        {"pyproject.toml": '[tool.hatch.build.targets.wheel.sources]\n"python/shop" = "shop"\n'},
        {"pyproject.toml": '[tool.pdm.build]\npackage-dir = "python"\n'},
        {"pyproject.toml": '[tool.uv.build-backend]\nmodule-root = "python"\n'},
        {"pyproject.toml": '[tool.scikit-build]\nwheel.packages = ["python/shop"]\n'},
        {"pyproject.toml": '[tool.scikit-build.wheel.packages]\nshop = "python/shop"\n'},
    ],
)
def test_a_folder_that_the_settings_name(tmp_path: Path, settings: dict[str, str]) -> None:
    files = {**settings, **_shop("python"), "tests/test_a.py": USE}
    assert _tools(tmp_path, files, "tests/test_a.py") == {"python/shop/tax.py": 1.0}


@pytest.mark.parametrize(
    "files",
    [
        {},
        {"pyproject.toml": '[project]\nname = "shop"\nkeywords = ["python"]\n'},  # describes the project, names no folder
        {"pyproject.toml": "[tool.hatch\n"},
        {"setup.py": 'print("python")\n'},
        # a setting that names the folder for something else
        {"pyproject.toml": '[tool.ruff]\nexclude = ["python"]\n'},
        {"pyproject.toml": '[tool.coverage.run]\nomit = ["python/shop"]\n'},
        {"pyproject.toml": '[tool.setuptools.packages.find]\nexclude = ["python"]\n'},
        {"setup.cfg": "[flake8]\nexclude = python\n"},
        {"tox.ini": "[testenv]\ncommands = ruff check python\n"},
        {"setup.py": 'from setuptools import find_packages, setup\nsetup(packages=find_packages(exclude=["python"]))\n'},
        # a package of another name, and a name that the file does not say
        {"pyproject.toml": '[tool.hatch.build.targets.wheel]\npackages = ["python/cart"]\n'},
        {"pyproject.toml": '[tool.hatch.build.targets.wheel.sources]\n"python" = "till"\n'},
        {"setup.py": 'from setuptools import setup\nsetup(package_dir={name(): "python"})\n'},
        # pytest reads the first of its files only
        {"pytest.ini": "[pytest]\n", "pyproject.toml": '[tool.pytest.ini_options]\npythonpath = ["python"]\n'},
        {"pyproject.toml": "[tool.setuptools]\npackage-dir = 3\n[tool.hatch.build]\nsources = 1\n[tool.poetry]\npackages = [1]\n"},
    ],
)
def test_a_folder_that_nothing_names_is_possible(tmp_path: Path, files: dict[str, str]) -> None:
    files = {**files, **_shop("python")}
    assert _tools(tmp_path / "a", {**files, "tests/test_a.py": USE}, "tests/test_a.py") == {"python/shop/tax.py": 0.6}
    inside = "def use():\n    from shop.tax import tool\n\n    tool()\n"
    assert _tools(tmp_path / "b", {**files, "tests/test_a.py": inside}, "tests/test_a.py") == {"python/shop/tax.py": 0.6}


@pytest.mark.parametrize("inside", ["", "    "])
def test_what_goes_through_a_possible_import_is_possible(tmp_path: Path, inside: str) -> None:
    user = USE.replace("shop.tax", "api") if not inside else "def use():\n    from api import tool\n\n    tool()\n"
    files = {**_shop("python"), "api.py": "from shop.tax import tool\n", "app.py": user}
    assert _tools(tmp_path, files, "app.py") == {"python/shop/tax.py": 0.6}


SETTINGS = '[build-system]\nrequires = ["hatchling"]\n'
TWO = {"a/pyproject.toml": SETTINGS, "b/pyproject.toml": SETTINGS, "c/pyproject.toml": SETTINGS}


@pytest.mark.parametrize(
    ("files", "user", "found"),
    [
        (_shop("a/src"), "a/tests/test_a.py", {"a/src/shop/tax.py": 1.0}),
        (_shop("a"), "a/tests/test_a.py", {"a/shop/tax.py": 1.0}),
        (_shop("a/src"), "b/src/cart/x.py", {"a/src/shop/tax.py": 1.0}),
        ({**_shop("a"), **_shop("b")}, "b/tests/test_a.py", {"b/shop/tax.py": 1.0}),  # each service has a ``shop``
        ({**_shop("a"), **_shop("b")}, "c/tests/test_a.py", {"a/shop/tax.py": 0.6, "b/shop/tax.py": 0.6}),
        ({**_shop("a"), **_shop("a/old")}, "a/tests/test_a.py", {"a/shop/tax.py": 1.0}),
        ({"a/src/shop/tax.py": TOOL}, "a/tests/test_a.py", {"a/src/shop/tax.py": 1.0}),  # a namespace package
        ({"other/shop/tax.py": TOOL}, "a/tests/test_a.py", {"other/shop/tax.py": 0.6}),
        ({"shop/pyproject.toml": SETTINGS, **_shop("shop")}, "shop/tests/test_a.py", {"shop/shop/tax.py": 1.0}),
        ({**_shop("a/src"), **_shop(".")}, "b/tests/test_a.py", {"shop/tax.py": 1.0}),  # the top of the repository
    ],
)
def test_projects_beside_each_other(tmp_path: Path, files: dict[str, str], user: str, found: dict[str, float]) -> None:
    files = {path.removeprefix("./"): text for path, text in files.items()}
    assert _tools(tmp_path, {**TWO, **files, user: USE}, user) == found


@pytest.mark.parametrize(
    ("beside", "found"),
    [
        ({"lib/redis.py": TOOL}, {"lib/redis.py": 0.6}),  # a file that has the name
        ({"lib/redis/__init__.py": TOOL}, {"lib/redis/__init__.py": 0.6}),
        ({"lib/redis.py": "def other(): ...\n"}, {}),
        ({"lib/redis/__init__.py": "", "lib/redis/cache.py": TOOL}, {}),
        ({"lib/redis.py": TOOL, "pyproject.toml": '[tool.pytest.ini_options]\npythonpath = ["lib"]\n'}, {"lib/redis.py": 1.0}),
    ],
)
def test_a_library_may_have_the_name_too(tmp_path: Path, beside: dict[str, str], found: dict[str, float]) -> None:
    files = {**beside, "app.py": USE.replace("shop.tax", "redis")}
    assert _tools(tmp_path / "a", files, "app.py") == found
    graph = build_python_graph(tmp_path / "b", files, dead_code=False)
    outside = [e for e in graph.get_edges(edge_type=EdgeType.IMPORTS, source_id="app.py:app.py:File") if "<external>" in e.target_id]
    assert bool(outside) == (1.0 not in found.values())


def test_a_name_of_pythons_own_library_is_that(tmp_path: Path) -> None:
    files = {"src/json/__init__.py": "", "src/json/tax.py": TOOL, "tests/test_a.py": USE.replace("shop", "json")}
    assert _tools(tmp_path, files, "tests/test_a.py") == {}


def test_an_update_gives_the_links_a_full_build_does(tmp_path: Path) -> None:
    use = USE.replace("shop", "till")

    def put(repo: Repo, folder: str) -> None:
        repo.write(f"{folder}till/__init__.py", "")
        repo.write(f"{folder}till/tax.py", TOOL)

    def first(repo: Repo) -> None:
        via = use.replace("till.tax", "cart.api")
        files = {"b/tests/test_a.py": use, "b/src/cart/api.py": "from till.tax import tool\n", "c/tests/test_b.py": via}
        for path, text in {**TWO, **files, "x/till/tax.py": TOOL}.items():
            repo.write(path, text)

    def gone(repo: Repo) -> None:
        for name in ("__init__.py", "tax.py"):
            (repo.path / "till" / name).unlink()

    steps = run_replay(
        tmp_path,
        [
            ("a loose folder", lambda repo: repo.write("notes.txt", "nothing of the graph's\n")),
            ("it becomes a package", lambda repo: repo.write("x/till/__init__.py", "")),
            ("the settings name it", lambda repo: repo.write("pyproject.toml", '[tool.pytest.ini_options]\npythonpath = ["x"]\n')),
            ("a project has its own", lambda repo: put(repo, "b/src/")),
            ("the top has one", lambda repo: put(repo, "")),
            ("no more", gone),
            ("the top has an empty one", lambda repo: repo.write("till/__init__.py", "")),
        ],
        initial_files={},
        start=[first],
    )

    def linked(graph: KnowledgeGraph, user: str) -> dict[str, float]:
        calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id=f"{user}:use:Function")
        return {e.target_id.split(":")[0]: e.confidence for e in calls}

    possible, certain, own, top = {"x/till/tax.py": 0.6}, {"x/till/tax.py": 1.0}, {"b/src/till/tax.py": 1.0}, {"till/tax.py": 1.0}
    expected = [possible, possible, certain, own, top, own, {}]
    for user in ("b/tests/test_a.py", "c/tests/test_b.py"):  # the second takes the name through b/src/cart/api.py
        assert [linked(step.full, user) for step in steps] == expected, user
        assert [linked(step.incremental, user) for step in steps[1:]] == expected[1:], user
    assert [step.name for step in steps[1:] if not step.incremental_path_taken] == ["the settings name it"]
