"""Exports and the public API of a library are dead-code roots.

Any repo: an explicit re-export (``from .core import Context as Context``) or an ``__all__`` entry keeps its
target alive. A library (packaging metadata, no console scripts; or ``public-api = true``): every public symbol
in a public module of a package is alive."""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, dead_status

CORE = (
    "class Context:\n"
    "    def scope(self):\n"
    "        return self\n"
    "\n\n"
    "class _Frame:\n"
    "    def push(self):\n"
    "        return self\n"
    "\n\n"
    "def make_order():\n"
    "    return 1\n"
    "\n\n"
    "def _make_draft():\n"
    "    return 1\n"
    "\n\n"
    "class Helper:\n"
    "    pass\n"
)
APP = "[project]\nname = 'shop'\n\n[project.scripts]\nshop = 'shop.cli:main'\n"
LIB = "[project]\nname = 'shop'\n"


def _alive_reason(graph, node_id: str) -> str:
    return (graph.get_node(node_id).metadata or {}).get("alive_reason", "")


def test_explicit_reexport_and_dunder_all_are_roots_in_any_repo(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "pyproject.toml": APP,
            "shop/cli.py": "def main():\n    return 0\n",
            "shop/core.py": CORE,
            "shop/__init__.py": "from .core import Context as Context\nfrom .core import make_order\n\n__all__ = ['make_order']\n",
        },
    )
    assert dead_status(graph, "shop/core.py:Context:Class") == "alive"
    assert "re-export" in _alive_reason(graph, "shop/core.py:Context:Class")
    assert dead_status(graph, "shop/core.py:make_order:Function") == "alive"


def test_plain_import_in_an_application_init_is_not_a_root(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "pyproject.toml": APP,
            "shop/cli.py": "def main():\n    return 0\n",
            "shop/core.py": CORE,
            "shop/__init__.py": "from .core import Helper\n",
        },
    )
    assert dead_status(graph, "shop/core.py:Helper:Class") == "dead"
    assert dead_status(graph, "shop/core.py:make_order:Function") == "dead"


def test_library_public_api_is_alive_and_private_names_are_not(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "pyproject.toml": LIB,
            "src/shop/__init__.py": "",
            "src/shop/core.py": CORE,
            "src/shop/_impl.py": "def hidden_engine():\n    return 1\n",
            "tests/helpers.py": "def build_fixture():\n    return 1\n",
        },
    )
    for nid in ("src/shop/core.py:Context:Class", "src/shop/core.py:Context.scope:Method", "src/shop/core.py:make_order:Function"):
        assert dead_status(graph, nid) == "alive", nid
        assert "public API" in _alive_reason(graph, nid)
    for nid in ("src/shop/core.py:_make_draft:Function", "src/shop/core.py:_Frame.push:Method", "src/shop/_impl.py:hidden_engine:Function"):
        assert dead_status(graph, nid) == "dead", nid
    # tests/ is never public API (its symbols are kept alive by the test classifier instead)
    assert "public API" not in _alive_reason(graph, "tests/helpers.py:build_fixture:Function")


def test_public_api_mode_can_be_switched_off(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "pyproject.toml": LIB + "\n[tool.code-intel.dead-code]\npublic-api = false\n",
            "shop/__init__.py": "",
            "shop/core.py": CORE,
        },
    )
    assert dead_status(graph, "shop/core.py:make_order:Function") == "dead"


def test_console_scripts_in_setup_py_make_an_application(tmp_path: Path) -> None:
    # Django declared its command in setup.py, then in setup.cfg: either place must give the same answer
    setup_py = "from setuptools import setup\n\nsetup(name='shop', entry_points={'console_scripts': ['shop = shop.cli:main']})\n"
    graph = build_python_graph(tmp_path, {"setup.py": setup_py, "shop/__init__.py": "", "shop/core.py": CORE})
    assert dead_status(graph, "shop/core.py:make_order:Function") == "dead"


def test_library_reexport_from_a_private_module_is_public_api(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "pyproject.toml": LIB,
            "shop/__init__.py": "from ._extension import load_extension\n",
            "shop/_extension.py": "def load_extension(app):\n    return app\n\n\ndef _private_hook():\n    return 1\n",
        },
    )
    assert dead_status(graph, "shop/_extension.py:load_extension:Function") == "alive"
    assert dead_status(graph, "shop/_extension.py:_private_hook:Function") == "dead"


SUB_SETUP = "from setuptools import find_packages, setup\n\nsetup(name='vision', package_dir={'': 'src'}, packages=find_packages('src'))\n"


def test_a_subproject_with_its_own_packaging_is_a_library(tmp_path: Path) -> None:
    # a research repository: an application at the root, with a packaged library under src/vision
    files = {
        "train.py": "def stale_entry():\n    return 1\n",
        "src/vision/setup.py": SUB_SETUP,
        "src/vision/src/vision/__init__.py": "",
        "src/vision/src/vision/core.py": CORE,
    }
    graph = build_python_graph(tmp_path, files)
    node = "src/vision/src/vision/core.py:make_order:Function"
    assert dead_status(graph, node) == "alive"
    assert _alive_reason(graph, node) == "alive_public_api: public API of a library, in vision.core"
    assert dead_status(graph, "src/vision/src/vision/core.py:_make_draft:Function") == "dead"
    assert dead_status(graph, "train.py:stale_entry:Function") == "dead"  # the root is no library


def test_a_subproject_that_declares_scripts_is_an_application(tmp_path: Path) -> None:
    setup_py = SUB_SETUP.replace(
        "find_packages('src'))", "find_packages('src'), entry_points={'console_scripts': ['v = vision.cli:main']})"
    )
    files = {"src/vision/setup.py": setup_py, "src/vision/src/vision/__init__.py": "", "src/vision/src/vision/core.py": CORE}
    graph = build_python_graph(tmp_path, files)
    assert dead_status(graph, "src/vision/src/vision/core.py:make_order:Function") == "dead"


def test_packaging_under_examples_makes_no_library(tmp_path: Path) -> None:
    files = {"examples/demo/setup.py": SUB_SETUP, "examples/demo/src/demo/__init__.py": "", "examples/demo/src/demo/core.py": CORE}
    graph = build_python_graph(tmp_path, files)
    assert dead_status(graph, "examples/demo/src/demo/core.py:make_order:Function") == "dead"


TRAIN = "def reward(x):\n    return x\n\n\ndef main():\n    return 0\n\n\nif __name__ == '__main__':\n    main()\n"


def test_a_module_the_repository_launches_is_a_program_not_api(tmp_path: Path) -> None:
    # a training script inside a packaged library, run by the repository's own launcher (a research repository's
    # run_scripts/*.sh running torchrun on src/pkg/train.py, across continuation lines)
    files = {
        "src/vision/setup.py": SUB_SETUP,
        "src/vision/src/vision/__init__.py": "",
        "src/vision/src/vision/core.py": CORE,
        "src/vision/src/vision/train.py": TRAIN,
        "src/vision/src/vision/evaluate.py": TRAIN,
        "src/vision/src/vision/serve.py": TRAIN,
        "src/vision/run_scripts/train.sh": (
            'cd src/vision\nFORCE_TORCHRUN=1 torchrun --nproc_per_node="${NUM_GPUS}" --nnodes=1 \\\n  src/vision/train.py --lr 1e-5\n'
        ),
        # -m runs a library module that has a __main__ block: still API
        "Makefile": "eval:\n\tcd src/vision && python -m vision.evaluate\n",
        "Dockerfile": 'CMD ["python", "-u", "src/vision/src/vision/serve.py"]\n',
        # a one-part path names only a module beside its launcher
        "scripts/demo.sh": "python core.py\n",
        # options with values written apart; the script's own arguments after it are not launches
        "src/vision/src/vision/score.py": TRAIN,
        "src/vision/src/vision/data.py": TRAIN,
        "run_scripts/eval.sh": (
            "accelerate launch --num_processes 2 --mixed_precision bf16 src/vision/src/vision/score.py"
            " --data src/vision/src/vision/data.py\n"
        ),
    }
    graph = build_python_graph(tmp_path, files)
    assert dead_status(graph, "src/vision/src/vision/train.py:reward:Function") == "dead"
    assert dead_status(graph, "src/vision/src/vision/serve.py:reward:Function") == "dead"
    assert dead_status(graph, "src/vision/src/vision/score.py:reward:Function") == "dead"
    assert dead_status(graph, "src/vision/src/vision/evaluate.py:reward:Function") == "alive"
    assert dead_status(graph, "src/vision/src/vision/data.py:reward:Function") == "alive"
    assert dead_status(graph, "src/vision/src/vision/core.py:make_order:Function") == "alive"


def test_a_path_a_launcher_only_mentions_is_not_a_launch(tmp_path: Path) -> None:
    # lint and coverage settings, COPY lines, commented-out commands and a standard-library -m name all mention a
    # library module without running it: its public names stay API
    files = {
        "pyproject.toml": LIB,
        "shop/__init__.py": "",
        "shop/core.py": CORE,
        "shop/plots.py": "def plot_curve():\n    return 1\n",
        "shop/http/__init__.py": "",
        "shop/http/server.py": "def make_server():\n    return 1\n",
        "Makefile": (
            "lint:\n\truff check shop/core.py\ndocs:\n\tcd docs && python -m http.server 8000\n"
            "test:\n\tpython -mpytest --doctest-modules shop/core.py\n"
        ),
        "shop/data/__init__.py": "",
        "shop/data/loader.py": "def load_split():\n    return 1\n",
        # the script is a variable: a path among its own arguments is not what runs
        "scripts/train.sh": "torchrun --nproc_per_node 8 $SCRIPT --dataset_script shop/data/loader.py\n",
        "codecov.yml": 'ignore:\n  - "shop/plots.py"\n',
        "Dockerfile": "COPY shop/core.py /app/shop/core.py\n",
        "scripts/old.sh": "# python shop/plots.py\nuv run ruff format shop/plots.py\n",
    }
    graph = build_python_graph(tmp_path, files)
    assert dead_status(graph, "shop/core.py:make_order:Function") == "alive"
    assert dead_status(graph, "shop/plots.py:plot_curve:Function") == "alive"
    assert dead_status(graph, "shop/http/server.py:make_server:Function") == "alive"
    assert dead_status(graph, "shop/data/loader.py:load_split:Function") == "alive"


def test_a_vendored_or_private_subproject_is_not_api(tmp_path: Path) -> None:
    files = {
        "app.py": "def main():\n    return 1\n\n\nif __name__ == '__main__':\n    main()\n",
        "_vendor/foo/setup.py": "from setuptools import setup\n\nsetup(name='foo', packages=['foo'])\n",
        "_vendor/foo/foo/__init__.py": "",
        "_vendor/foo/foo/api.py": "def unused_vendored():\n    return 1\n",
        "third_party/bar/pyproject.toml": "[project]\nname = 'bar'\n",
        "third_party/bar/bar/__init__.py": "",
        "third_party/bar/bar/api.py": "def unused_third_party():\n    return 1\n",
    }
    graph = build_python_graph(tmp_path, files)
    assert dead_status(graph, "_vendor/foo/foo/api.py:unused_vendored:Function") == "dead"
    assert dead_status(graph, "third_party/bar/bar/api.py:unused_third_party:Function") == "dead"
