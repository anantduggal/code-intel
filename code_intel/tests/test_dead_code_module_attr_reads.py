"""An attribute read through a module outside the repository reads that module, not a repository symbol of the same
name: ``whisper.tokenizer.get_tokenizer(...)`` keeps no local ``get_tokenizer`` alive, ``os.path.join`` no local
``join``. Only a name that the file binds by plain ``import`` statements of outside modules, and binds in no other way,
counts as such a module; every other read keeps counting, which errs toward alive."""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph
from pipeline.package_names import declared_import_names
from pipeline.references import read_names_in_source

TOKENIZER = (
    "import os\n"
    "import whisper\n"
    "\n\n"
    "def get_tokenizer(name):\n"
    "    return name\n"
    "\n\n"
    "def join(*parts):\n"
    "    return '/'.join(parts)\n"
    "\n\n"
    "def whisper_tokenizer(language):\n"
    "    return whisper.tokenizer.get_tokenizer(language=language), os.path.join('models', language)\n"
)

ORDERS = """\
def apply_discount(order):
    return order


def loads(text):
    return text


def tokenize(text):
    return text
"""

REGISTRY = (
    "import json\n"
    "import os\n"
    "import shop.orders\n"
    "from whisper import tokenizer\n"
    "\n\n"
    "def join(*parts):\n"
    "    return parts\n"
    "\n\n"
    "def parse(json):\n"
    "    return json.loads('{}')\n"
    "\n\n"
    "HANDLERS = [shop.orders.apply_discount, tokenizer.tokenize]\n"
    "PARSED = parse(None)\n"
    "PAIR = (os.path.join, join)\n"
)


def _meta(graph, node_id: str) -> dict:
    node = graph.get_node(node_id)
    assert node is not None, node_id
    return node.metadata or {}


def test_a_read_through_an_outside_module_keeps_no_repository_symbol_alive(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "voice/tokenizer.py": TOKENIZER,
            "main.py": "from voice.tokenizer import whisper_tokenizer\n\nwhisper_tokenizer('en')\n",
        },
    )
    assert _meta(graph, "voice/tokenizer.py:whisper_tokenizer:Function").get("dead_status") == "alive"
    for name in ("get_tokenizer", "join"):
        meta = _meta(graph, f"voice/tokenizer.py:{name}:Function")
        assert (meta.get("dead_status"), meta.get("dead_detail")) == ("dead", "confirmed"), (name, meta)


def test_repository_rebound_and_from_imported_roots_keep_their_reads(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, {"shop/orders.py": ORDERS, "shop/registry.py": REGISTRY})
    # a repository module, a root the file also binds as a parameter, a root bound by a from-import, and a plain read
    # of the same name on the same line as an outside module's attribute
    for node_id in (
        "shop/orders.py:apply_discount:Function",
        "shop/orders.py:loads:Function",
        "shop/orders.py:tokenize:Function",
        "shop/registry.py:join:Function",
    ):
        assert _meta(graph, node_id).get("dead_status") == "alive", node_id


def test_a_package_installed_under_another_name_is_the_repositorys_own(tmp_path: Path) -> None:
    # package_dir={"mypkg": "src"} installs src/core.py as mypkg.core: the read is the repository's own. The console
    # script makes the repository an application, so only that read can keep helper alive
    setup = (
        "from setuptools import setup\n\n"
        "setup(name='mypkg', package_dir={'mypkg': 'src'}, packages=['mypkg'],\n"
        "      entry_points={'console_scripts': ['run-it = run_it:main']})\n"
    )
    files = {
        "setup.py": setup,
        "src/__init__.py": "",
        "src/core.py": "def helper(x):\n    return x\n",
        "run_it.py": "import mypkg.core\n\nmypkg.core.helper(1)\n",
    }
    graph = build_python_graph(tmp_path, files)
    assert _meta(graph, "src/core.py:helper:Function").get("dead_status") == "alive"


def test_a_repository_whose_root_is_a_package_keeps_every_read(tmp_path: Path) -> None:
    # its import name is not its directory's: checked out as toolkit-main, it is still imported as toolkit
    root = tmp_path / "toolkit-main"
    files = {
        "__init__.py": "",
        "core.py": "def helper(x):\n    return x\n",
        "run_it.py": "import toolkit.core\n\ntoolkit.core.helper(1)\n",
    }
    graph = build_python_graph(root, files)
    assert _meta(graph, "core.py:helper:Function").get("dead_status") == "alive"


def test_a_registered_function_reached_through_an_outside_registry_stays_alive(tmp_path: Path) -> None:
    # @torch.library.custom_op("myns::fused_gelu") makes the function callable as torch.ops.myns.fused_gelu
    ops = (
        "import torch\n\n\n"
        "@torch.library.custom_op('myns::fused_gelu', mutates_args=())\n"
        "def fused_gelu(x):\n    return x\n\n\n"
        "def join(*parts):\n    return parts\n"
    )
    main = "import os\nimport torch\n\n\ndef run(x):\n    return torch.ops.myns.fused_gelu(x), os.path.join('a')\n\n\nrun(1)\n"
    graph = build_python_graph(tmp_path, {"ops.py": ops, "main.py": main})
    assert _meta(graph, "ops.py:fused_gelu:Function").get("dead_status") == "alive"
    assert _meta(graph, "ops.py:join:Function").get("dead_status") == "dead"  # not registered: os.path.join is not it


def test_packaging_names_through_constants_and_hatch_sources_are_the_repositorys(tmp_path: Path) -> None:
    setup = "from setuptools import setup\n\nNAME = 'mypkg'\nsetup(name=NAME, package_dir={NAME: 'src'}, packages=[NAME])\n"
    hatch = "[tool.hatch.build.targets.wheel.sources]\n'lib' = 'mytool'\n"
    files = {
        "a/setup.py": setup,
        "a/src/__init__.py": "",
        "a/src/core.py": "def helper(x):\n    return x\n",
        "a/run_it.py": "import mypkg.core\n\nmypkg.core.helper(1)\n",
        "b/pyproject.toml": hatch,
        "b/lib/__init__.py": "",
        "b/lib/core.py": "def tool_helper(x):\n    return x\n",
        "b/run_it.py": "import mytool.core\n\nmytool.core.tool_helper(1)\n",
    }
    graph = build_python_graph(tmp_path, files)
    assert _meta(graph, "a/src/core.py:helper:Function").get("dead_status") == "alive"
    assert _meta(graph, "b/lib/core.py:tool_helper:Function").get("dead_status") == "alive"


def test_an_attribute_of_an_object_on_an_outside_module_may_be_the_repositorys(tmp_path: Path) -> None:
    # flask.g.store is an object the application stored; its load_items may be a repository method. Only a module's
    # member (os.path.join, two attributes deep) is outside
    store = "class Store:\n    def load_items(self):\n        return []\n\n\ndef join(*parts):\n    return parts\n"
    view = (
        "import os\n"
        "import flask\n\n"
        "from shop.store import Store\n\n\n"
        "def cart():\n"
        "    flask.g.store = Store()\n"
        "    return flask.g.store.load_items(), os.path.join('a')\n\n\n"
        "cart()\n"
    )
    graph = build_python_graph(tmp_path, {"shop/store.py": store, "shop/view.py": view})
    assert _meta(graph, "shop/store.py:Store.load_items:Method").get("dead_status") == "alive"
    assert _meta(graph, "shop/store.py:join:Function").get("dead_status") == "dead"


def test_malformed_packaging_metadata_adds_no_names_and_fails_nothing(tmp_path: Path) -> None:
    # packaging tools ship broken pyproject.toml files as test fixtures; a FIFO or a link must not be read either
    bad = {
        "fixtures/a/pyproject.toml": 'project = "not-a-table"\n',
        "fixtures/b/pyproject.toml": "[tool.poetry]\npackages = true\n",
        "fixtures/c/pyproject.toml": '[tool.flit]\nmodule = "x"\n[tool.setuptools]\npackage-dir = ["src"]\n',
        "fixtures/d/pyproject.toml": "[project\nname = ",
        "fixtures/e/setup.cfg": "[metadata\nname=",
        "fixtures/f/setup.py": "setup(name=",
    }
    files = {**bad, **{p.rsplit("/", 1)[0] + "/mod.py": "def f():\n    return 1\n" for p in bad}}
    files["app.py"] = "def main():\n    return 1\n\n\nmain()\n"
    graph = build_python_graph(tmp_path, files)
    assert _meta(graph, "app.py:main:Function").get("dead_status") == "alive"
    (tmp_path / "linked").mkdir()
    (tmp_path / "linked" / "pyproject.toml").symlink_to(tmp_path / "fixtures" / "a" / "pyproject.toml")
    assert declared_import_names(tmp_path, ["linked/mod.py", "fixtures/c/mod.py"]) == frozenset()


def test_the_name_reads_of_a_source_are_unchanged() -> None:
    src = "import os\n\nPATH = os.path.join('a', 'b')\n"
    assert {name for name, _line in read_names_in_source(src.encode())} == {"os", "path", "join"}
