"""What no use is seen of is dead only when there can be none that the repository does not show: else suspected, with the reason."""

from __future__ import annotations

import ast
import time
import tracemalloc
from pathlib import Path
from typing import Any

import pytest

from code_intel.graph import KnowledgeGraph
from code_intel.tests.graph_fixture import build_python_graph
from pipeline.unseen_uses import unseen_uses

APP = {
    "pyproject.toml": "[project]\nname = 'shop'\n\n[project.scripts]\nshop = 'shop.cli:main'\n",
    "shop/__init__.py": "",
    "shop/cli.py": "def main():\n    return 0\n",
}
SOCKET = "import socket\n\n\nclass Tunnel:\n    def open(self):\n        return {given}\n\n    def _decref_socketios(self):\n        return 1\n\n    def _spare(self):\n        return 1\n\n\ndef main():\n    return Tunnel().open()\n"
HANDED = "import socket\n\n\nclass Tunnel:\n    def _decref_socketios(self):\n        return 1\n\n    def _spare(self):\n        return 1\n\n\ndef main():\n    {line}\n"
BY_SOCKET = ("shop/cli.py:Tunnel._decref_socketios:Method", "socket.py")
OWN_BASE = "import threading\n\nfrom shop.base import Base\n\n\nclass Quiet(Base):\n    def run(self):\n        return threading.active_count()\n\n\nQuiet()\n"
STORE = "from shop.table import TABLE\n\n\nclass Store:\n    def run(self):\n        return self.{how}\n\n    def _load(self):\n        return 1\n\n    def by_name(self, name):\n        return TABLE[name](self)\n\n\ndef _line():\n    return 1\n\n\ndef main():\n    return Store().run()\n"

SUSPECTED = {
    "a decorator of a library": (
        {"noxfile.py": "import nox\n\n\n@nox.session\ndef lint(session):\n    return 1\n"},
        "noxfile.py:lint:Function",
        "@nox.session, whose code is not in this repository",
    ),
    "a decorator of an object that a library made": (
        {"shop/jobs.py": "from tasks import Queue\n\nqueue = Queue()\n\n\n@queue.on('paid')\ndef _send(order):\n    return order\n"},
        "shop/jobs.py:_send:Function",
        "@queue.on",
    ),
    "a decorator of Python that keeps it": (
        {"shop/end.py": "import atexit\n\n\n@atexit.register\ndef _bye():\n    return 1\n"},
        "shop/end.py:_bye:Function",
        "@atexit.register",
    ),
    "used only by such a one": (
        {
            "noxfile.py": "import nox\n\n\ndef clone(session):\n    return 1\n\n\n@nox.session\ndef lint(session):\n    return clone(session)\n"
        },
        "noxfile.py:clone:Function",
        "only by lint (noxfile.py:9)",
    ),
    "handed to Python, which calls it": (
        {"shop/cli.py": SOCKET.format(given="socket.SocketIO(self, 'r')")},
        "shop/cli.py:Tunnel._decref_socketios:Method",
        "socket.py",
    ),
    "a method that Python's base class calls": (
        {
            "shop/log.py": "import logging\n\nBase = logging.StreamHandler\n\n\nclass Quiet(Base):\n    def handleError(self, record):\n        return 1\n\n\nQuiet()\n"
        },
        "shop/log.py:Quiet.handleError:Method",
        "logging/__init__.py",
    ),
    "a method that Python calls on a class two files up": (
        {"shop/base.py": "import threading\n\nTurn = threading.Thread\n\n\nclass Base(Turn):\n    pass\n", "shop/log.py": OWN_BASE},
        "shop/log.py:Quiet.run:Method",
        "Base is a Turn",
    ),
    "handed to Python in a variable": (
        {"shop/cli.py": HANDED.format(line="t = Tunnel()\n    with socket.SocketIO(t, 'r'):\n        pass")},
        *BY_SOCKET,
    ),
    "handed over by the seventh name": (
        {
            "shop/cli.py": HANDED.format(
                line="t = Tunnel()\n    a = t\n    b = a\n    c = b\n    d = c\n    e = d\n    f = e\n    socket.SocketIO(f, 'r')"
            )
        },
        *BY_SOCKET,
    ),
    "handed over as one of a pair": (
        {"shop/cli.py": HANDED.format(line="t, mode = Tunnel(), 'r'\n    socket.SocketIO(t, mode)")},
        *BY_SOCKET,
    ),
    "handed over as it is made": ({"shop/cli.py": HANDED.format(line="socket.SocketIO(Tunnel(), 'r')")}, *BY_SOCKET),
    "handed over by a parameter's name": (
        {"shop/cli.py": HANDED.format(line="pass\n\n\ndef keep(t: Tunnel):\n    socket.SocketIO(t, 'r')")},
        *BY_SOCKET,
    ),
    "a field that is handed over": (
        {
            "shop/cli.py": HANDED.format(
                line="Holder()\n\n\nclass Holder:\n    def __init__(self):\n        self.t = Tunnel()\n        socket.SocketIO(self.t, 'r')"
            )
        },
        *BY_SOCKET,
    ),
    "handed over in another file": (
        {
            "shop/cli.py": HANDED.format(line="pass"),
            "shop/use.py": "import socket\n\nfrom shop.cli import Tunnel\n\nt = Tunnel()\nsocket.SocketIO(t, 'r')\n",
        },
        *BY_SOCKET,
    ),
    "an object of a class below is handed over": (
        {"shop/cli.py": HANDED.format(line="socket.SocketIO(Wide(), 'r')\n\n\nclass Wide(Tunnel):\n    pass")},
        *BY_SOCKET,
    ),
    "a file that a tool loads": (
        {"docs/conf.py": "project = 'shop'\n\n\ndef setup(app):\n    return app\n"},
        "docs/conf.py:setup:Function",
        "docs/conf.py stands apart",
    ),
}
DEAD = {
    "a decorator of Python that only wraps": (
        {"shop/a.py": "import functools\n\n\n@functools.lru_cache(maxsize=1)\ndef _old():\n    return 1\n"},
        "shop/a.py:_old:Function",
    ),
    "one that Python takes from another file of its own": (
        {"shop/a.py": "import unittest\n\n\n@unittest.skip('old')\ndef _old():\n    return 1\n"},
        "shop/a.py:_old:Function",
    ),
    "one of typing": ({"shop/a.py": "import typing as t\n\n\n@t.final\nclass _Old:\n    pass\n"}, "shop/a.py:_Old:Class"),
    "one of the repository that only wraps": (
        {
            "shop/deco.py": "def timed(fn):\n    return fn\n",
            "shop/a.py": "from shop.deco import timed\n\n\n@timed\ndef _old():\n    return 1\n",
        },
        "shop/a.py:_old:Function",
    ),
    "handed out, but Python knows no such name": (
        {"shop/cli.py": SOCKET.format(given="socket.SocketIO(self, 'r')")},
        "shop/cli.py:Tunnel._spare:Method",
    ),
    "a name that Python knows, on an object that stays": (
        {"shop/cli.py": SOCKET.format(given="1")},
        "shop/cli.py:Tunnel._decref_socketios:Method",
    ),
    "a name that Python knows, under a class of the project": (
        {"shop/base.py": "class Base:\n    pass\n", "shop/log.py": OWN_BASE},
        "shop/log.py:Quiet.run:Method",
    ),
    "under a class of Python that does not call it": (
        {"shop/base.py": "import argparse\n\n\nclass Base(argparse.Action):\n    pass\n", "shop/log.py": OWN_BASE},
        "shop/log.py:Quiet.run:Method",
    ),
    "handed to a function of the project": (
        {
            "shop/keep.py": "def keep(it):\n    return 1\n",
            "shop/cli.py": SOCKET.format(given="keep(self)").replace("import socket\n", "import socket\n\nfrom shop.keep import keep\n"),
        },
        "shop/cli.py:Tunnel._decref_socketios:Method",
    ),
    "another method of an object that is handed over": (
        {"shop/cli.py": HANDED.format(line="t = Tunnel()\n    socket.SocketIO(t, 'r')")},
        "shop/cli.py:Tunnel._spare:Method",
    ),
    "the other one of a pair is handed over": (
        {"shop/cli.py": HANDED.format(line="t, mode = Tunnel(), 'r'\n    socket.SocketIO(mode)")},
        "shop/cli.py:Tunnel._decref_socketios:Method",
    ),
    "another object is handed over": (
        {"shop/cli.py": HANDED.format(line="Tunnel()\n    socket.SocketIO(Other(), 'r')\n\n\nclass Other:\n    pass")},
        "shop/cli.py:Tunnel._decref_socketios:Method",
    ),
    "handed to a function of the project in a variable": (
        {"shop/cli.py": HANDED.format(line="t = Tunnel()\n    keep(t)\n\n\ndef keep(it):\n    return 1")},
        "shop/cli.py:Tunnel._decref_socketios:Method",
    ),
    "a method of another class whose name is told": (
        {"shop/cli.py": STORE.format(how="by_name('_load')") + "\n\nclass Other:\n    def _load(self):\n        return 1\n\n\nOther()\n"},
        "shop/cli.py:Other._load:Method",
    ),
    "its name in text for another object": (
        {"shop/cli.py": STORE.format(how="run") + "\n\nprint('_load')\n"},
        "shop/cli.py:Store._load:Method",
    ),
    "a private name in a file that a tool loads": ({"docs/conf.py": "def _old(app):\n    return app\n"}, "docs/conf.py:_old:Function"),
    "a module of the program that nobody imports": (
        {"shop/legacy.py": "def old_total():\n    return 1\n"},
        "shop/legacy.py:old_total:Function",
    ),
    "a script": ({"scripts/run.py": "def old():\n    return 1\n\n\nprint('done')\n"}, "scripts/run.py:old:Function"),
    "an application's public name": ({"shop/cart.py": "def total():\n    return 1\n"}, "shop/cart.py:total:Function"),
}


def _meta(graph: KnowledgeGraph, symbol: str) -> dict[str, Any]:
    node = graph.get_node(symbol)
    assert node is not None and node.metadata is not None, symbol
    return node.metadata


def _status(graph: KnowledgeGraph, symbol: str) -> str:
    return _meta(graph, symbol)["dead_status"]


@pytest.mark.parametrize(("files", "symbol", "why"), SUSPECTED.values(), ids=SUSPECTED)
def test_what_may_be_used_without_showing_it_is_suspected(tmp_path: Path, files: dict[str, str], symbol: str, why: str) -> None:
    meta = _meta(build_python_graph(tmp_path, APP | files), symbol)
    assert (meta["dead_status"], meta["dead_detail"]) == ("suspected", "unseen_use")
    assert why in meta["dead_reason"]


@pytest.mark.parametrize(("files", "symbol"), DEAD.values(), ids=DEAD)
def test_what_cannot_be_used_is_dead(tmp_path: Path, files: dict[str, str], symbol: str) -> None:
    assert _status(build_python_graph(tmp_path, APP | files), symbol) == "dead"


@pytest.mark.parametrize("exports", ["from .core import Shop as Shop\n", "from .core import Shop\n\n__all__ = ['Shop']\n"])
def test_a_package_that_exports_names_is_a_library_although_it_has_a_command(tmp_path: Path, exports: str) -> None:
    core = "class _Base:\n    def close(self):\n        return 1\n\n    def _sweep(self):\n        return 1\n\n\nclass Shop(_Base):\n    def pay(self):\n        return 1\n"
    files = {"shop/__init__.py": exports, "shop/core.py": core, "shop/inner/deep.py": "def total():\n    return 1\n"}
    graph = build_python_graph(tmp_path, APP | files)
    for symbol in ("shop/core.py:Shop.pay:Method", "shop/core.py:_Base.close:Method", "shop/inner/deep.py:total:Function"):
        assert _status(graph, symbol) == "alive", symbol
    assert _status(graph, "shop/core.py:_Base._sweep:Method") == "dead"


def test_the_public_methods_of_an_exported_class_are_its_users(tmp_path: Path) -> None:
    client = "class Client:\n    def get(self):\n        return 1\n\n    def _retry(self):\n        return 1\n"
    files = {"pyproject.toml": "[project]\nname = 'shop'\n", "shop/__init__.py": "from ._client import Client\n", "shop/_client.py": client}
    graph = build_python_graph(
        tmp_path, files | {"tests/test_client.py": "from shop import Client\n\n\ndef test_get():\n    assert Client().get()\n"}
    )
    assert _status(graph, "shop/_client.py:Client.get:Method") == "alive"
    assert _status(graph, "shop/_client.py:Client._retry:Method") == "dead"


@pytest.mark.parametrize(("comment", "status"), [("  # noqa: F401", "alive"), ("", "dead")])
def test_an_import_that_stays_on_purpose_is_a_use(tmp_path: Path, comment: str, status: str) -> None:
    files = {"shop/_low.py": "LIMIT = {1: 2}\n", "shop/high.py": f"from ._low import (LIMIT){comment}\n"}
    meta = _meta(build_python_graph(tmp_path, APP | files), "shop/_low.py:LIMIT:Constant")
    assert meta["dead_status"] == status
    if status == "dead":  # without it, high.py no longer loads
        assert "imported at shop/high.py:1, where nothing reads it" in meta["dead_evidence"]


def test_python_calls_a_module_for_a_name_that_it_lacks(tmp_path: Path) -> None:
    files = {
        "shop/late.py": "def __getattr__(name):\n    return name\n\n\ndef __dir__():\n    return []\n\n\ndef __spare__():\n    return 1\n"
    }
    graph = build_python_graph(tmp_path, APP | files)
    assert [_status(graph, f"shop/late.py:{name}:Function") for name in ("__getattr__", "__dir__", "__spare__")] == [
        "alive",
        "alive",
        "dead",
    ]


LONG = {
    "a chain of calls": "def query(q):\n    return q" + ".where(1)" * 1500 + "\n",
    "a sum of texts": "TEXT = " + " + ".join(["'a'"] * 10_000) + "\n",
    "a type": "def pay(x: " + "list[" * 90 + "int" + "]" * 90 + "): ...\n",
    "a decorator": "@app" + ".on(1)" * 1500 + "\ndef _old(): ...\n",
    "a base class": "class Row(make" + ".by(1)" * 1500 + "):\n    def close(self): ...\n",
}


@pytest.mark.parametrize("code", LONG.values(), ids=LONG)
def test_an_expression_of_any_length_ends_no_build(tmp_path: Path, code: str) -> None:
    tunnel = HANDED.format(line="socket.SocketIO(Tunnel(), 'r')")
    graph = build_python_graph(tmp_path, APP | {"shop/cli.py": f"{tunnel}\n\n{code}", "shop/__init__.py": f"{code}\n__all__ = []\n"})
    status = {name: _status(graph, f"shop/cli.py:Tunnel.{name}:Method") for name in ("_decref_socketios", "_spare")}
    try:
        ast.parse(code)
    except RecursionError:  # then nobody has read who gets a Tunnel
        assert status == {"_decref_socketios": "suspected", "_spare": "suspected"}
    else:
        assert status == {"_decref_socketios": "suspected", "_spare": "dead"}


ROUND = {
    "a name that is set to a field of itself": "    while n:\n        n = n.up\n        socket.SocketIO(n, 'r')\n",
    "two names in a circle": "    a, b = n, n\n    while a:\n        a, b = b.up, a.up\n        socket.SocketIO(b, 'r')\n",
    "thousands of lines": "".join(f"    n = n.up\n    a{i} = n\n    socket.SocketIO(a{i}, 'r')\n" for i in range(500)),
}


@pytest.mark.parametrize("body", ROUND.values(), ids=ROUND)
def test_a_name_that_leads_back_to_itself_ends_no_build(tmp_path: Path, body: str) -> None:
    tree = "class Node:\n    def __init__(self):\n        self.up = Node()\n\n    def _decref_socketios(self): ...\n\n    def _spare(self): ...\n"
    code = f"import socket\n\n\n{tree}\n\ndef main():\n    n = Node()\n{body}"
    graph = build_python_graph(tmp_path, APP | {"shop/cli.py": code}, dead_code=False)
    asked = {f"shop/cli.py:Node.{name}:Method" for name in ("_decref_socketios", "_spare")}
    tracemalloc.start()
    began = time.process_time()
    methods = {node.id: node for node in graph.iter_nodes() if node.id in asked}
    found = unseen_uses(graph, methods, tmp_path, lambda _: False)
    seconds, (_, most) = time.process_time() - began, tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert found.keys() == {"shop/cli.py:Node._decref_socketios:Method"}
    assert seconds < 20 and most < 200 << 20
