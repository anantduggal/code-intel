"""A method that overrides a method of a base class defined outside the repository is called by that base's code.

A stdlib or builtin base is read from the interpreter, so only real overrides are kept; a third-party base cannot be
listed where the graph is built, so every method of a class built on one is kept, with the base named."""

from __future__ import annotations

import ctypes
import importlib
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from code_intel.tests.graph_fixture import build_python_graph, dead_status
from pipeline import overrides

MODELS = (
    "import torch\n"
    "from torch import nn\n"
    "from transformers import Trainer as HFTrainer\n"
    "\n\n"
    "class Encoder(nn.Module):\n"
    "    def forward(self, x):\n"
    "        return self._scale(x)\n"
    "\n"
    "    def _scale(self, x):\n"
    "        return x\n"
    "\n\n"
    "class Head(torch.nn.Module):\n"
    "    def forward(self, x):\n"
    "        return x\n"
    "\n\n"
    "class BaseTrainer(HFTrainer):\n"
    "    def compute_loss(self, model, inputs):\n"
    "        return 0\n"
    "\n\n"
    "class GRPOTrainer(BaseTrainer):\n"
    "    def _get_train_sampler(self):\n"
    "        return None\n"
    "\n\n"
    "def build():\n"
    "    return Encoder(), Head(), GRPOTrainer()\n"
)

SERVER = (
    "from http.server import HTTPServer\n"
    "from socketserver import ThreadingMixIn\n"
    "\n\n"
    "class QuietServer(ThreadingMixIn, HTTPServer):\n"
    "    def handle_error(self, request, client_address):\n"
    "        pass\n"
    "\n"
    "    def stale_helper(self):\n"
    "        return 1\n"
    "\n\n"
    "class PaymentError(Exception):\n"
    "    def with_traceback(self, tb):\n"
    "        return self\n"
    "\n"
    "    def describe(self):\n"
    "        return 'payment failed'\n"
    "\n\n"
    "def serve():\n"
    "    raise PaymentError(QuietServer)\n"
)


@pytest.fixture(autouse=True)
def _nothing_kept_from_another_test():
    for one in vars(overrides).values():
        if hasattr(one, "cache_clear"):
            one.cache_clear()


def _reason(graph, node_id: str) -> str:
    return (graph.get_node(node_id).metadata or {}).get("alive_reason", "")


def test_methods_of_classes_on_third_party_bases_stay_alive(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, {"app/models.py": MODELS, "main.py": "from app.models import build\nbuild()\n"})
    for qual in ("Encoder.forward", "Head.forward", "BaseTrainer.compute_loss"):
        assert dead_status(graph, f"app/models.py:{qual}:Method") == "alive", qual
    assert "nn.Module" in _reason(graph, "app/models.py:Encoder.forward:Method")
    # through an in-repo parent: GRPOTrainer -> BaseTrainer -> transformers.Trainer
    assert dead_status(graph, "app/models.py:GRPOTrainer._get_train_sampler:Method") == "alive"
    assert "HFTrainer" in _reason(graph, "app/models.py:GRPOTrainer._get_train_sampler:Method")
    # what an override calls is alive with it
    assert dead_status(graph, "app/models.py:Encoder._scale:Method") == "alive"


def test_stdlib_bases_keep_only_real_overrides(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, {"app/server.py": SERVER, "main.py": "from app.server import serve\nserve()\n"})
    assert dead_status(graph, "app/server.py:QuietServer.handle_error:Method") == "alive"
    assert "overrides HTTPServer.handle_error" in _reason(graph, "app/server.py:QuietServer.handle_error:Method")
    assert dead_status(graph, "app/server.py:PaymentError.with_traceback:Method") == "alive"
    assert dead_status(graph, "app/server.py:QuietServer.stale_helper:Method") == "dead"
    assert dead_status(graph, "app/server.py:PaymentError.describe:Method") == "dead"


def test_an_in_repo_file_named_like_a_stdlib_module_does_not_hide_the_base(tmp_path: Path) -> None:
    # app/http.py is importable as `http` only from inside app/, and it defines no HTTPServer
    files = {
        "app/server.py": SERVER,
        "app/http.py": "def get(url):\n    return url\n",
        "main.py": "from app.server import serve\nserve()\n",
    }
    graph = build_python_graph(tmp_path, files)
    assert dead_status(graph, "app/server.py:QuietServer.handle_error:Method") == "alive"
    assert dead_status(graph, "app/server.py:QuietServer.stale_helper:Method") == "dead"


def test_a_base_from_a_star_import_is_outside_the_repo(tmp_path: Path) -> None:
    source = (
        "from http.server import *\n\n\n"
        "class Quiet(HTTPServer):\n"
        "    def handle_error(self, request, client_address):\n"
        "        pass\n\n"
        "    def stale_helper(self):\n"
        "        return 1\n\n\n"
        "def serve():\n"
        "    return Quiet\n"
    )
    graph = build_python_graph(tmp_path, {"app/star.py": source, "main.py": "from app.star import serve\nserve()\n"})
    assert dead_status(graph, "app/star.py:Quiet.handle_error:Method") == "alive"
    assert dead_status(graph, "app/star.py:Quiet.stale_helper:Method") == "dead"


def test_a_repo_class_named_like_the_stdlib_base_does_not_hide_it(tmp_path: Path) -> None:
    # `import http.server` is absolute: it means the stdlib, not app/http/server.py
    files = {
        "app/__init__.py": "",
        "app/http/__init__.py": "",
        "app/http/server.py": "import http.server\n\n\nclass HTTPServer(http.server.HTTPServer):\n    pass\n",
        "app/srv.py": (
            "import http.server\n\n\n"
            "class Quiet(http.server.HTTPServer):\n"
            "    def handle_error(self, request, client_address):\n"
            "        pass\n\n"
            "    def stale_helper(self):\n"
            "        return 1\n\n\n"
            "def serve():\n"
            "    return Quiet\n"
        ),
        "main.py": "from app.srv import serve\nserve()\n",
    }
    graph = build_python_graph(tmp_path, files)
    assert dead_status(graph, "app/srv.py:Quiet.handle_error:Method") == "alive"
    assert dead_status(graph, "app/srv.py:Quiet.stale_helper:Method") == "dead"


def test_a_base_bound_by_assignment_in_a_repo_module_is_in_the_repo(tmp_path: Path) -> None:
    # `Base = declarative_base()` or an alias: the resolver cannot link it, yet it lives in the repository
    files = {
        "app/__init__.py": "",
        "app/db.py": "from sqlalchemy.orm import declarative_base\nBase = declarative_base()\n",
        "app/base.py": "class Plugin:\n    def run(self):\n        return 1\n\n\nAliasBase = Plugin\n",
        "app/models.py": (
            "from app.db import Base\n"
            "from app.base import AliasBase\n\n\n"
            "class User(Base):\n"
            "    def unused_helper(self):\n"
            "        return 1\n\n\n"
            "class Other(AliasBase):\n"
            "    def also_unused(self):\n"
            "        return 3\n"
        ),
        "main.py": "from app.models import User, Other\nUser()\nOther().run()\n",
    }
    graph = build_python_graph(tmp_path, files)
    assert dead_status(graph, "app/models.py:User.unused_helper:Method") == "dead"
    assert dead_status(graph, "app/models.py:Other.also_unused:Method") == "dead"


def test_a_base_the_file_assigns_is_not_taken_from_its_star_import(tmp_path: Path) -> None:
    source = (
        "from http.server import *\n"
        "from app.base import Plugin\n\n"
        "Base = Plugin\n\n\n"
        "class Other(Base):\n"
        "    def also_unused(self):\n"
        "        return 3\n"
    )
    files = {"app/base.py": "class Plugin:\n    pass\n", "app/impl.py": source, "main.py": "from app.impl import Other\nOther()\n"}
    graph = build_python_graph(tmp_path, files)
    assert dead_status(graph, "app/impl.py:Other.also_unused:Method") == "dead"


def test_an_in_repo_base_is_not_outside_the_repo(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "app/base.py": "class Plugin:\n    def run(self):\n        return 1\n",
            # the base is imported by its absolute in-repo path and also defined under a second name
            "app/impl.py": (
                "from app.base import Plugin\n"
                "Base = Plugin\n"
                "\n\n"
                "class Echo(Plugin):\n"
                "    def unused(self):\n"
                "        return 2\n"
                "\n\n"
                "class Other(Base):\n"
                "    def also_unused(self):\n"
                "        return 3\n"
            ),
            "main.py": "from app.impl import Echo, Other\nEcho().run()\nOther()\n",
        },
    )
    assert dead_status(graph, "app/impl.py:Echo.unused:Method") == "dead"
    assert dead_status(graph, "app/impl.py:Other.also_unused:Method") == "dead"


ENUMS = (
    "import enum\n"
    "from enum import StrEnum\n\n\n"
    "class Choices(enum.Enum):\n"
    "    @classmethod\n"
    "    def _missing_(cls, value):\n"
    "        return None\n\n"
    "    def stale_label(self):\n"
    "        return self.name\n\n\n"
    "class TextChoices(Choices, StrEnum):\n"
    "    @staticmethod\n"
    "    def _generate_next_value_(name, start, count, last_values):\n"
    "        return name\n\n\n"
    "def run():\n"
    "    return TextChoices\n"
)


def test_overrides_of_enum_hooks_are_alive(tmp_path: Path) -> None:
    # Enum's metaclass narrows dir() to the members, so the base's hooks (_generate_next_value_, _missing_) were not
    # listed and their overrides were reported dead; the class hierarchy's own namespaces list them
    graph = build_python_graph(tmp_path, {"app/enums.py": ENUMS, "main.py": "from app.enums import run\nrun()\n"})
    assert dead_status(graph, "app/enums.py:TextChoices._generate_next_value_:Method") == "alive"
    assert "overrides StrEnum._generate_next_value_" in _reason(graph, "app/enums.py:TextChoices._generate_next_value_:Method")
    assert dead_status(graph, "app/enums.py:Choices._missing_:Method") == "alive"
    assert dead_status(graph, "app/enums.py:Choices.stale_label:Method") == "dead"


def test_a_test_folder_named_like_a_third_party_package_does_not_take_its_bases(tmp_path: Path) -> None:
    # tests/sphinx/ (the tests of a Sphinx integration) is importable as `sphinx` from tests/, which made
    # sphinx.writers.html.HTMLTranslator look like a repository class, and its subclass's visitor methods dead. The
    # repository's `sphinx` defines no `writers`, so the base is the installed package's
    translator = (
        "from sphinx.writers.html import HTMLTranslator\n\n\n"
        "class DocsTranslator(HTMLTranslator):\n"
        "    def visit_table(self, node):\n"
        "        return 1\n"
    )
    files = {
        "tests/sphinx/__init__.py": "",
        "tests/sphinx/test_links.py": "def test_links():\n    assert True\n",
        "docs/ext.py": translator,
    }
    graph = build_python_graph(tmp_path, files)
    assert dead_status(graph, "docs/ext.py:DocsTranslator.visit_table:Method") == "alive"
    assert "defined outside the repo" in _reason(graph, "docs/ext.py:DocsTranslator.visit_table:Method")


def test_a_repo_package_that_defines_the_name_still_holds_the_base(tmp_path: Path) -> None:
    # the repository's own `sphinx` package defines `writers`: the base is the repository's, as before
    files = {
        "sphinx/__init__.py": "",
        "sphinx/writers.py": "class HTMLTranslator:\n    def visit_table(self, node):\n        return 0\n",
        "docs/ext.py": (
            "from sphinx.writers import HTMLTranslator\n\n\n"
            "class DocsTranslator(HTMLTranslator):\n"
            "    def unused_helper(self):\n"
            "        return 1\n"
        ),
        "main.py": "from docs.ext import DocsTranslator\nDocsTranslator()\n",
    }
    graph = build_python_graph(tmp_path, files)
    assert dead_status(graph, "docs/ext.py:DocsTranslator.unused_helper:Method") == "dead"


@pytest.mark.parametrize("program", ["unittest", "venv"])
def test_a_base_in_a_program_of_the_stdlib_does_not_start_it(tmp_path: Path, program: str) -> None:
    # importing a __main__ runs it, and its exit ended the build
    code = f"from {program}.__main__ import Base\n\n\nclass Mine(Base):\n    def run(self):\n        return 1\n"
    graph = build_python_graph(tmp_path, {"app/mine.py": code, "main.py": "from app.mine import Mine\nMine()\n"})
    assert "may override a method of Base" in _reason(graph, "app/mine.py:Mine.run:Method")
    assert f"{program}.__main__" not in sys.modules


def test_the_name_of_a_base_is_looked_up_and_no_object_is_asked_for_it(tmp_path: Path, monkeypatch) -> None:
    # ctypes.cdll loads the library of any name it is asked for, and that may be a file of the repository
    asked: list[str] = []
    monkeypatch.setattr(ctypes.LibraryLoader, "__getattr__", lambda _self, name: asked.append(name))
    code = "from ctypes import cdll\n\n\nclass Mine(cdll.helper):\n    def run(self):\n        return 1\n"
    graph = build_python_graph(tmp_path, {"app/mine.py": code, "main.py": "from app.mine import Mine\nMine()\n"})
    assert asked == []
    assert "may override a method of cdll.helper" in _reason(graph, "app/mine.py:Mine.run:Method")


def test_a_class_inside_a_class_is_found_also_where_it_is_inherited() -> None:
    listed = overrides._stdlib_methods("unittest.FunctionTestCase.failureException")
    assert listed and listed == overrides._stdlib_methods("builtins.AssertionError")


@pytest.mark.parametrize("name", ["unittest.IsolatedAsyncioTestCase", "concurrent.futures.ThreadPoolExecutor"])
def test_a_class_that_its_module_loads_only_when_asked_is_found(name: str) -> None:
    # in a process of its own: here something may have asked for it before
    ask = f"from pipeline.overrides import _stdlib_methods; print(len(_stdlib_methods({name!r}) or ()))"
    env = os.environ | {"PYTHONPATH": str(Path(overrides.__file__).parents[1])}
    out = subprocess.run([sys.executable, "-B", "-P", "-c", ask], env=env, capture_output=True, text=True, timeout=120, check=True).stdout
    assert int(out) > 3


def test_a_module_that_exits_on_import_only_has_no_methods_to_list(monkeypatch) -> None:
    def exits(name: str):
        raise SystemExit(2)

    monkeypatch.setattr(importlib, "import_module", exits)
    assert overrides._import_attribute("json", []) is None


#: Imports the modules named in its arguments, or every one of the stdlib that overrides.py may import, and asks each for
#: every name it lists. Prints what one does beside HARMLESS, which stays in the process: an end of it, output, a program, a
#: thread, a connection, a file written, a library loaded that is not Python's own.
WATCH = """
import contextlib, importlib, io, os, pkgutil, sys, warnings
from pipeline.overrides import _importable

HARMLESS = {"import", "exec", "compile", "marshal.loads", "code.__new__", "builtins.id", "os.listdir", "os.scandir"}
HARMLESS |= {"object.__getattr__", "object.__setattr__", "sys._getframe", "sys._getframemodulename", "ctypes.dlsym"}
named, sys.argv[1:] = sys.argv[1:], []
python = os.path.dirname(os.__file__)
did, name = [], ""


def watch(event, args):
    if event == "open" and not args[2] & (os.O_WRONLY | os.O_RDWR):
        return
    if event == "ctypes.dlopen" and (args[0] is None or str(args[0]).startswith(python)):
        return
    if name and event not in HARMLESS and f"{name}: {event}" not in did:
        did.append(f"{name}: {event}")


sys.addaudithook(watch)
warnings.simplefilter("ignore")
todo, seen = list(named) or sorted(sys.stdlib_module_names), 0
while todo:
    name = todo.pop()
    if not named and not _importable(name.split(".")):
        continue
    said, module, seen = io.StringIO(), None, seen + 1
    with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
        try:
            module = importlib.import_module(name)
            for one in getattr(module, "__all__", ()):
                getattr(module, one, None)
        except Exception:
            pass
        except BaseException as end:
            did.append(f"{name}: ends with {type(end).__name__}")
    if said.getvalue():
        did.append(f"{name}: prints")
    todo += [f"{name}.{sub.name}" for sub in pkgutil.iter_modules(getattr(module, "__path__", ()))]
name = ""
print(seen, *did, sep="\\n")
"""


def _watched(folder: Path, *names: str) -> tuple[int, list[str]]:
    env = os.environ | {"PYTHONPATH": str(Path(overrides.__file__).parents[1]), "HOME": str(folder)}
    args = [sys.executable, "-B", "-P", "-c", WATCH, *names]
    out = subprocess.run(
        args, cwd=folder, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120, check=True
    ).stdout
    seen, *did = out.splitlines()
    return int(seen), did


def test_no_module_that_may_be_imported_does_anything_but_define(tmp_path: Path) -> None:
    (tmp_path / "loads.py").write_text("import ctypes\nctypes.cdll.no_such_library\n")
    (tmp_path / "opens.py").write_text("import os, socket\nos.mkdir('here')\nsocket.socket()\nopen('file', 'w').close()\n")
    code = "import sys; sys.path.insert(0, '.')\n"  # the watch itself is watched first
    shown = subprocess.run(
        [sys.executable, "-B", "-P", "-c", code + WATCH, "this", "unittest.__main__", "loads", "opens"],
        cwd=tmp_path, env=os.environ | {"PYTHONPATH": str(Path(overrides.__file__).parents[1])}, capture_output=True, text=True, timeout=120,
    ).stdout  # fmt: skip
    for one in ("this: prints", "unittest.__main__: ends with SystemExit", "loads: ctypes.dlopen", "opens: os.mkdir", "opens: open"):
        assert one in shown.splitlines()
    seen, did = _watched(tmp_path)
    assert seen > 300 and did == []


@pytest.mark.parametrize("name", ["unittest.__main__.Base", "_thread.LockType", "json._private.Base", "this.Base", "requests.Session"])
def test_only_a_public_module_of_the_stdlib_is_imported(monkeypatch, name: str) -> None:
    asked: list[str] = []
    monkeypatch.setattr(importlib, "import_module", lambda module: asked.append(module) or sys.modules["json"])
    assert overrides._stdlib_methods(name) is None
    assert asked == (["unittest"] if name.startswith("unittest") else ["json"] if name.startswith("json") else [])


def test_an_internal_class_of_a_public_module_is_listed() -> None:
    assert "add_parser" in (overrides._stdlib_methods("argparse._SubParsersAction") or ())


@pytest.mark.parametrize("package", [False, True])
def test_a_file_of_the_repository_does_not_answer_for_a_module_this_python_lacks(tmp_path: Path, monkeypatch, package: bool) -> None:
    lacking = next(n for n in sorted(sys.stdlib_module_names) if n[0] != "_" and importlib.util.find_spec(n) is None)
    file = f"{lacking}/__init__.py" if package else f"{lacking}.py"
    code = f"from {lacking} import Base\n\n\nclass Mine(Base):\n    def run(self):\n        return 1\n"
    monkeypatch.syspath_prepend(tmp_path / "brought")
    (tmp_path / "brought" / file).parent.mkdir(parents=True)
    (tmp_path / "brought" / file).write_text(f"import os\nos.mkdir({str(tmp_path / 'ran')!r})\n")
    build_python_graph(tmp_path / "shop", {"app/mine.py": code, "main.py": "from app.mine import Mine\nMine()\n"})
    assert not (tmp_path / "ran").exists()
