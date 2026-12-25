"""What a package re-exports does not depend on the order its packages are visited in, and an aliased re-export is
recorded under the name the package binds.

``_build_reexport_map`` records, per package, the names its ``__init__.py`` binds with ``from X import name``. It
visited packages in set order, so in an order that changes with the hash seed. Each pass read the map that pass was
still filling, a package that had resolved one name was never visited again, and three passes bounded a chain. A name
a package re-exports from a package visited after it was missing in some builds and present in others. It also recorded
``from X import a as b`` under ``a``, a name the package does not bind: ``from pkg import a`` then resolved where
Python raises ImportError.
"""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_python_graph, write_repo
from code_intel.tests.hermetic_git import GIT_SETTINGS
from pipeline.file_walker import walk_repo
from pipeline.import_resolver import ModuleFiles, _build_reexport_map
from pipeline.parser import parse_repo

CHAIN = 6  # packages; the old visit order got the whole chain in 1 of 720 orders, and never past three hops


def _reexports(root: Path, files: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, str]]:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", GIT_SETTINGS)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    write_repo(root, files)
    graph, symbols = parse_repo(walk_repo(root), root)
    return _build_reexport_map(ModuleFiles(graph, root), symbols, root)


def _chain() -> dict[str, str]:
    """p0 re-exports x from p1, ... p4 from p5, which binds it from its own module; each package also re-exports a
    name of its own module, which it resolves in a first pass."""
    files: dict[str, str] = {}
    for i in range(CHAIN):
        files[f"p{i}/mod.py"] = f"def own{i}():\n    return {i}\n"
        files[f"p{i}/__init__.py"] = f"from p{i}.mod import own{i}\nfrom p{i + 1} import x\n"
    last = CHAIN - 1
    files[f"p{last}/mod.py"] += "\n\ndef x():\n    return 0\n"
    files[f"p{last}/__init__.py"] = f"from p{last}.mod import own{last}, x\n"
    return files


def test_a_name_re_exported_along_a_chain_of_packages_is_in_each_of_their_maps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reexports = _reexports(tmp_path, _chain(), monkeypatch)
    assert {package: names.get("x") for package, names in sorted(reexports.items())} == {
        f"p{i}": f"p{CHAIN - 1}.mod:x" for i in range(CHAIN)
    }


def test_a_package_records_an_aliased_re_export_under_its_alias(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = {
        "shop/__init__.py": "from .cart import Cart as Basket\nfrom .cart import total\n",
        "shop/cart.py": "class Cart:\n    pass\n\n\ndef total():\n    return 0\n",
    }
    assert _reexports(tmp_path, files, monkeypatch) == {"shop": {"Basket": "shop.cart:Cart", "total": "shop.cart:total"}}


def test_an_import_of_the_original_name_of_an_aliased_re_export_resolves_nowhere(tmp_path: Path) -> None:
    files = {
        "shop/__init__.py": "from .cart import Cart as Basket\n",
        "shop/cart.py": "class Cart:\n    pass\n",
        "good.py": "from shop import Basket\n",
        "bad.py": "from shop import Cart\n",  # Python raises ImportError: shop binds Basket, not Cart
    }
    graph = build_python_graph(tmp_path, files, dead_code=False)

    def imported(path: str) -> set[str]:
        return {e.target_id for e in graph.get_edges(edge_type=EdgeType.IMPORTS) if e.source_id == f"{path}:{path}:File"}

    assert "shop/cart.py:Cart:Class" in imported("good.py")
    assert "shop/cart.py:Cart:Class" not in imported("bad.py")


#: A public toy tree whose build changed with the hash seed before: under some seeds ``from p2 import x2`` resolved to
#: p2/mod.py's x2 (p2 re-exports it only as ``x2_a1``, so Python raises ImportError), under others it did not.
SEED_TREE = {
    "p0/__init__.py": "from p0.mod import own0\nfrom p1 import x0 as x0_a1\n",
    "p0/mod.py": "def own0():\n    return 0\n\n\ndef x0():\n    return 0\n",
    "p1/__init__.py": "from p1.mod import own1\nfrom p2.mod import x2\n",
    "p1/mod.py": "def own1():\n    return 1\n\n\ndef x1():\n    return 1\n",
    "p2/__init__.py": "from p2.mod import own2\nfrom p1 import x2 as x2_a1\n",
    "p2/mod.py": "def own2():\n    return 2\n\n\ndef x2():\n    return 2\n",
    "use.py": (
        "from p0 import x1 as n0\nfrom p2 import own2 as n1\nfrom p2 import x2 as n2\nfrom p0 import x0 as n3\n\n\n"
        "def run():\n    return n0() + n1() + n2() + n3()\n"
    ),
}
_EDGES = """
import json, sys
from pathlib import Path
from code_intel.tests.graph_fixture import build_python_graph
graph = build_python_graph(Path(sys.argv[1]), json.loads(sys.argv[2]), dead_code=False)
print(json.dumps(sorted([e.source_id, e.target_id, str(e.type), e.confidence] for e in graph.iter_edges()
                        if str(e.type).endswith(("IMPORTS", "CALLS")))))
"""


def test_a_build_does_not_depend_on_the_hash_seed(tmp_path: Path) -> None:
    code = Path(__file__).resolve().parents[2]
    builds = {}
    for seed in (0, 1, 2):  # each build in its own interpreter: the seed is fixed when Python starts
        env = {**os.environ, "PYTHONHASHSEED": str(seed), "PYTHONPATH": str(code)}
        root = tmp_path / f"seed{seed}"
        run = subprocess.run(
            [sys.executable, "-c", _EDGES, str(root), json.dumps(SEED_TREE)],
            cwd=code,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        builds[seed] = json.loads(run.stdout.strip().splitlines()[-1])
    assert builds[0] == builds[1] == builds[2]
    assert not any(t == "p2/mod.py:x2:Function" and s == "use.py:use.py:File" for s, t, _, _ in builds[0])


@pytest.mark.parametrize("root", ["", "src/", "lib/", "services/shop/"])
@pytest.mark.parametrize("through", ["shop", "shop.api", "shop.all"])
def test_a_name_is_followed_as_each_module_imports_it(tmp_path: Path, root: str, through: str) -> None:
    """``from shop.tax import tool`` in a file of ``src/shop`` is ``src/shop/tax.py`` also for who takes ``tool`` from it."""
    files = {
        f"{root}shop/__init__.py": "from shop.tax import tool\n",
        f"{root}shop/api.py": "from shop.tax import tool\n",
        f"{root}shop/all.py": "from shop.api import *\n",
        f"{root}shop/tax.py": "def tool(): ...\n",
        f"{root}shop/cart.py": f"from {through} import tool\n\n\ndef use():\n    tool()\n",
    }
    if root == "services/shop/":
        files["shop/__init__.py"], files["shop/tax.py"] = "", "def tool(): ...\n"  # another service's package of that name
    graph = build_python_graph(tmp_path, files, dead_code=False)
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id=f"{root}shop/cart.py:use:Function")
    assert {(e.target_id, e.confidence) for e in calls} == {(f"{root}shop/tax.py:tool:Function", 1.0)}


@pytest.mark.parametrize("imported", ["tool", "*"])
def test_a_name_is_followed_through_more_modules_than_python_nests_calls(tmp_path: Path, imported: str) -> None:
    modules, limit = 300, sys.getrecursionlimit()
    files = {f"m{i}.py": f"from m{i + 1} import {imported}\n" for i in range(modules)}
    files |= {f"m{modules}.py": "def tool(): ...\n", "app.py": "from m0 import tool\n\n\ndef use():\n    tool()\n"}
    sys.setrecursionlimit(len(inspect.stack(0)) + 200)  # Python's own 1,000 would need five times the modules
    try:
        graph = build_python_graph(tmp_path, files, dead_code=False)
    finally:
        sys.setrecursionlimit(limit)
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id="app.py:use:Function")
    assert [e.target_id for e in calls] == [f"m{modules}.py:tool:Function"]


@pytest.mark.parametrize("defined", [True, False])
def test_modules_that_import_each_other_come_to_an_end(tmp_path: Path, defined: bool) -> None:
    ring = {f"r{i}.py": "".join(f"from r{j} import *\n" for j in range(12) if j != i) for i in range(12)}
    ring["r7.py"] += "def tool(): ...\n" if defined else ""
    graph = build_python_graph(tmp_path, {**ring, "app.py": "from r0 import tool\n\n\ndef use():\n    tool()\n"}, dead_code=False)
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id="app.py:use:Function")
    assert [e.target_id for e in calls] == (["r7.py:tool:Function"] if defined else [])
