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
from pipeline import unseen_uses as unseen
from pipeline.py_fixtures import Fixtures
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

IN_CORE = "import functools\nfrom typing import cast\n\nfrom tool import keep, on\n\nREG = []\n\n\n"
_INNER = "def inner(*args):\n        return fn(*args)\n\n    return inner\n"
# A decorator of the project that may give the def into other hands: (its code, how it is written above the def)
KEEPING = {
    "gives it to a helper": ("def add(fn):\n    REG.insert(0, fn)\n\n\ndef x(fn):\n    add(fn)\n    return fn\n", "@x"),
    "marks it": ("def x(fn):\n    fn.is_task = True\n    return fn\n", "@x"),
    "gives it to a library": ("def x(fn):\n    return on('paid')(fn)\n", "@x"),
    "makes an object of it": (
        "class Task:\n    def __init__(self, fn):\n        self.fn = fn\n\n\ndef x(fn):\n    return Task(fn)\n",
        "@x",
    ),
    "is a class": ("class x:\n    def __init__(self, fn):\n        self.fn = fn\n        REG.insert(0, self)\n", "@x"),
    "is a variable": ("def add(kind, fn):\n    keep(fn)\n    return fn\n\n\nx = functools.partial(add, 'a')\n", "@x"),
    "a factory that calls what it is given": (
        "def x(on=REG.append):\n    def around(fn):\n        return on(fn) or fn\n\n    return around\n",
        "@x()",
    ),
    "a default of the inner def": (f"def x(fn):\n    {_INNER.replace('*args)', '*args, _k=keep(fn))', 1)}", "@x"),
    "a type of the inner def": (f"def x(fn):\n    {_INNER.replace('*args)', '*args: keep(fn))', 1)}", "@x"),
    "a second decorator on the inner def": (f"def x(fn):\n    @keep\n    @functools.wraps(fn)\n    {_INNER}", "@x"),
    "a wraps of the project": (f"def wraps(fn):\n    keep(fn)\n    return lambda w: w\n\n\ndef x(fn):\n    @wraps(fn)\n    {_INNER}", "@x"),
    "a name that is bound twice": ("def x(fn):\n    return fn\n\n\nx = keep\n", "@x"),
    "an own one where the library is missing": (
        "try:\n    from tool import x\nexcept ImportError:\n\n    def x(fn):\n        return fn\n",
        "@x",
    ),
    "something of what it makes": ("def x(size):\n    def around(fn):\n        return fn\n\n    return around\n", "@x(1).y"),
}
WRAPPING = {
    "bare": (f"def x(fn):\n    {_INNER}", "@x"),
    "with wraps": (f"def x(fn):\n    @functools.wraps(fn)\n    {_INNER}", "@x"),
    "async, typed, with a text": (
        "def x(fn: 'F') -> 'F':\n    'Times it.'\n\n    @functools.wraps(fn)\n    async def inner(*args: int, **more: dict[str, int]) -> int:\n"
        "        return await fn(*args, **more)\n\n    return cast('F', inner)\n",
        "@x",
    ),
    "a factory": (
        "def x(size=1):\n    def around(fn):\n        @functools.wraps(fn)\n        def inner(*args):\n            return fn(*args, size)\n\n"
        "        return inner\n\n    return around\n",
        "@x(size=3)",
    ),
}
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
    "partial, which gives it to another": (
        {
            "shop/a.py": "import functools\n\n\ndef on(kind, fn):\n    return kind, fn\n\n\n@functools.partial(on, 'paid')\ndef _send():\n    return 1\n"
        },
        "shop/a.py:_send:Function",
        "@functools.partial",
    ),
    "a member of an enum": (
        {
            "shop/a.py": "import enum\n\n\nclass Step(enum.Enum):\n    @enum.member\n    def _pay():\n        return 1\n\n\nprint([s.value() for s in Step])\n"
        },
        "shop/a.py:Step._pay:Method",
        "@enum.member",
    ),
    "a method of a class that a library has": (
        {"shop/a.py": "import tool\n\n\n@tool.plugin\nclass Audit:\n    def run(self):\n        return 1\n"},
        "shop/a.py:Audit.run:Method",
        "a member of Audit, which is handed to @tool.plugin",
    ),
    "a method of a class that a decorator of the project has": (
        {
            "shop/a.py": "ALL = {}\n\n\ndef add(cls):\n    ALL.update({cls.__name__: cls})\n    return cls\n\n\n@add\nclass Audit:\n    def run(self):\n        return 1\n"
        },
        "shop/a.py:Audit.run:Method",
        "a member of Audit, which is handed to @add (shop/a.py:4)",
    ),
    "a method that such a class inherits": (
        {
            "shop/base.py": "class Base:\n    def run(self):\n        return 1\n",
            "shop/a.py": "import tool\nfrom shop.base import Base\n\n\n@tool.plugin\nclass Audit(Base):\n    pass\n",
        },
        "shop/base.py:Base.run:Method",
        "a member of Audit, which is handed to @tool.plugin",
    ),
    "a method of a class in such a class": (
        {"shop/a.py": "import tool\n\n\n@tool.plugin\nclass Audit:\n    class Admin:\n        def run(self):\n            return 1\n"},
        "shop/a.py:Audit.Admin.run:Method",
        "a member of Audit, which is handed to @tool.plugin",
    ),
    "the class of a method that a library has": (
        {"shop/a.py": "import tool\n\n\nclass Audit:\n    @staticmethod\n    @tool.task\n    def run():\n        return 1\n"},
        "shop/a.py:Audit:Class",
        "the class of run, which is handed to @tool.task",
    ),
    "one of Python's own that calls it": (
        {"shop/a.py": "import operator\n\n\n@operator.call\ndef _start():\n    return 1\n"},
        "shop/a.py:_start:Function",
        "@operator.call",
    ),
    "one that getattr finds": (
        {"shop/a.py": "import tool\n\n\n@getattr(tool, 'task')\ndef _start():\n    return 1\n"},
        "shop/a.py:_start:Function",
        "@getattr",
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


def _decorated(code: str, line: str) -> dict[str, str]:
    return APP | {"shop/core.py": IN_CORE + code, "shop/a.py": f"from shop.core import x\n\n\n{line}\ndef _paid():\n    return 1\n"}


@pytest.mark.parametrize(("code", "line"), KEEPING.values(), ids=KEEPING)
def test_a_decorator_of_the_project_that_may_do_more_than_wrap_is_a_use(tmp_path: Path, code: str, line: str) -> None:
    assert _status(build_python_graph(tmp_path, _decorated(code, line)), "shop/a.py:_paid:Function") != "dead"


PURE, FAST = "def timed(fn):\n    return fn\n", "from tool import keep\n\n\ndef timed(fn):\n    return keep(fn)\n"
#: Which of two a name is, another file or a missing library decides: (the file of the def, what stands in shop/__init__.py)
PASSED_ON = {
    "by a package": (
        "from shop import timed\n@timed\n",
        "try:\n    from .fast import timed\nexcept ImportError:\n    from .pure import timed\n",
    ),
    "by a package that wraps it": (
        "from shop import timed\n@timed\n",
        "from .pure import timed\nfrom tool import keep\n\ntimed = keep(timed)\n",
    ),
    "by the file itself, as a module": (
        "try:\n    from shop import fast as deco\nexcept ImportError:\n    from shop import pure as deco\n@deco.timed\n",
        "",
    ),
    "by another file of the same name": ("from .jobs.pure import timed\n@timed\n", ""),
    "by the package, which names another file so": ("from shop import pure\n@pure.timed\n", "from . import fast as pure\n"),
    "a stand-in for a library": ("try:\n    import tool\nexcept ImportError:\n    from shop import pure as tool\n@tool.timed\n", ""),
    "one beside it, or Python's": (
        "try:\n    from .fast import timed as cache\nexcept ImportError:\n    from functools import cache\n@cache\n",
        "",
    ),
    "a star import over a builtin": ("from .fast import *\n@staticmethod\n", ""),
}


@pytest.mark.parametrize(("above", "package"), PASSED_ON.values(), ids=PASSED_ON)
def test_a_decorator_that_may_be_another_one_is_a_use(tmp_path: Path, above: str, package: str) -> None:
    jobs = "try:\n    from ..fast import timed\nexcept ImportError:\n    from ..pure import timed\n"
    files = {
        "shop/__init__.py": package,
        "shop/jobs/__init__.py": "",
        "shop/jobs/pure.py": jobs,
        "shop/pure.py": PURE,
        "shop/fast.py": FAST,
        "shop/a.py": f"{above}def _paid():\n    return 1\n",
    }
    assert _status(build_python_graph(tmp_path, APP | files), "shop/a.py:_paid:Function") != "dead"


@pytest.mark.parametrize(
    "line", ["from shop.pure import timed", "from .pure import timed", "from shop import pure", "from . import pure as p"]
)
def test_a_plain_decorator_that_is_named_where_it_stands_keeps_nothing(tmp_path: Path, line: str) -> None:
    written = f"{line.split()[-1]}.timed" if not line.endswith("timed") else "timed"
    files = {"shop/pure.py": PURE, "shop/a.py": f"{line}\n\n\n@{written}\ndef _paid():\n    return 1\n"}
    assert _status(build_python_graph(tmp_path, APP | files), "shop/a.py:_paid:Function") == "dead"


@pytest.mark.parametrize(("code", "line"), WRAPPING.values(), ids=WRAPPING)
def test_a_decorator_of_the_project_that_only_wraps_is_none(tmp_path: Path, code: str, line: str) -> None:
    assert _status(build_python_graph(tmp_path, _decorated(code, line)), "shop/a.py:_paid:Function") == "dead"


def test_the_reason_says_where_the_decorator_stands(tmp_path: Path) -> None:
    meta = _meta(build_python_graph(tmp_path, _decorated(*KEEPING["marks it"])), "shop/a.py:_paid:Function")
    assert "handed to @x (shop/core.py:9), which may do more than wrap it" in meta["dead_reason"]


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
    found = unseen_uses(graph, methods, tmp_path)
    seconds, (_, most) = time.process_time() - began, tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert found.keys() == {"shop/cli.py:Node._decref_socketios:Method"}
    assert seconds < 20 and most < 200 << 20


def test_only_where_an_object_may_get_to_who_calls_it_is_asked_what_a_name_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """json calls no method of the name, so nobody has to know what these thirty give it: in pytest 1,210 scopes were worked out for 156."""
    looked_into: list[str] = []
    settled = unseen._settled
    monkeypatch.setattr(unseen, "_settled", lambda names, bound, scope: looked_into.append(scope.qualified) or settled(names, bound, scope))
    code = HANDED.format(line="t = Tunnel()\n    socket.SocketIO(t, 'r')").replace("import socket\n", "import json\nimport socket\n")
    tells = "".join(f"\n\ndef tell{i}():\n    t = Tunnel()\n    return json.dumps(t), socket.gethostbyname('shop')\n" for i in range(30))
    meta = _meta(build_python_graph(tmp_path, APP | {"shop/cli.py": code + tells}), BY_SOCKET[0])
    assert meta["dead_detail"] == "unseen_use" and sorted(looked_into) == ["cli.py", "main"]


def test_what_a_function_returns_is_known_without_the_fixtures_of_the_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whether ``make`` is a fixture was looked up in a list of all of them, 1 second in a large project; without a decorator it is none."""
    code = HANDED.format(line="socket.SocketIO(make(), 'r')\n\n\ndef make():\n    return Tunnel()")
    graph = build_python_graph(tmp_path, APP | {"shop/cli.py": code}, dead_code=False)
    listed: list[Fixtures] = []
    make = Fixtures.__init__
    monkeypatch.setattr(Fixtures, "__init__", lambda self, *of: listed.append(self) or make(self, *of))
    found = unseen_uses(graph, {node.id: node for node in graph.iter_nodes() if node.id == BY_SOCKET[0]}, tmp_path)
    assert found.keys() == {BY_SOCKET[0]} and not listed
