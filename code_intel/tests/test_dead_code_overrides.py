"""A method that overrides a method of a base class defined outside the repository is called by that base's code.

A stdlib or builtin base is read from the interpreter, so only real overrides are kept; a third-party base cannot be
listed where the graph is built, so every method of a class built on one is kept, with the base named."""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, dead_status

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
