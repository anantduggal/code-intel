"""The part of asking a type checker that every language shares: when it is asked, which program, and which symbol a declaration is."""

from __future__ import annotations

import importlib.machinery
import sys
import types

import pytest

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline import checker
from pipeline.build import RepoPlan, language_phases
from pipeline.checker import Answers, Declaration, native_program, symbol_at
from pipeline.languages.base import BaseLanguagePlugin, RepoCtx

SOURCE = b"def use(f): f()\n\n\nclass Cart:\n    def total(self): ...\n    def total(self, tax): ...\n"


def _node(name: str, kind: NodeKind, line: int) -> Node:
    return Node(id=f"a.py:{name}:{kind}", name=name.rpartition(".")[2], kind=kind, file_path="a.py", start_line=line)


@pytest.mark.parametrize(
    ("declared", "symbol"),
    [
        (Declaration("a.py", 1, 4), "a.py:use:Function"),
        (Declaration("a.py", 1, 8), None),  # the parameter on its line
        (Declaration("a.py", 4, 6), "a.py:Cart:Class"),
        (Declaration("a.py", 5, 8, "Cart.total"), "a.py:Cart.total:Method"),  # the graph has the last one of the two
        (Declaration("a.py", 5, 8), None),
        (Declaration("b.py", 1, 4), None),
    ],
)
def test_the_symbol_that_a_declaration_is(declared, symbol):
    graph = KnowledgeGraph()
    for node in (_node("use", NodeKind.FUNCTION, 1), _node("Cart", NodeKind.CLASS, 4), _node("Cart.total", NodeKind.METHOD, 6)):
        graph.add_node(node)
    assert symbol_at(graph, lambda file: SOURCE)(declared) == symbol


def test_what_it_says_of_a_place():
    answers = Answers({("a.py", 1, 0): [Declaration("b.py", 1, 4)], ("a.py", 2, 0): []})
    assert [answers.at("a.py", line, 0) for line in (1, 2, 3)] == [[Declaration("b.py", 1, 4)], [], None]


def test_the_program_is_the_one_installed_with_us(tmp_path, monkeypatch):
    """Never one from the PATH or from the project."""
    (tmp_path / "pyrefly").write_text("")
    (tmp_path / "pyrefly").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(checker.sysconfig, "get_path", lambda name: str(tmp_path / "scripts"))
    assert native_program("python") is None
    assert native_program("nothing") is None
    package = types.ModuleType("code_intel_own")
    vars(package)["PROGRAM"] = tmp_path / "pyrefly"
    package.__spec__ = importlib.machinery.ModuleSpec("code_intel_own", None)
    monkeypatch.setitem(sys.modules, "code_intel_own", package)
    assert native_program("own") == tmp_path / "pyrefly"


class _Asked(BaseLanguagePlugin):
    id = "asked"

    def __init__(self) -> None:
        self.seen: list[Answers | None] = []

    def ask_checker(self, graph, ctx, files=None):
        return Answers()

    def trace_calls(self, graph, symtab, ctx):
        self.seen.append(ctx.answers)
        return graph


@pytest.mark.parametrize(("switch", "seen"), [("1", [Answers()]), ("0", [None]), (None, [None])])
def test_a_build_asks_only_when_it_is_switched_on(tmp_path, monkeypatch, switch, seen):
    if switch is None:
        monkeypatch.delenv("CODE_INTEL_CHECKER", raising=False)
    else:
        monkeypatch.setenv("CODE_INTEL_CHECKER", switch)
    plugin, ctx = _Asked(), RepoCtx(name="a", root=tmp_path)
    language_phases([RepoPlan(ctx=ctx, plugins=[plugin], full_walk=False)])
    assert plugin.seen == seen
    assert ctx.answers is None


def _version_of(package: str) -> str:
    if package != "pyrefly":
        raise checker.importlib.metadata.PackageNotFoundError(package)
    return "1.2"


def test_which_checkers_a_build_asks(tmp_path, monkeypatch):
    program = tmp_path / "checks"
    program.write_text("one")
    monkeypatch.setattr(checker, "native_program", lambda language: program if language in ("python", "go") else None)
    monkeypatch.setattr(checker.importlib.metadata, "version", _version_of)
    monkeypatch.setenv("CODE_INTEL_CHECKER", "1")
    go, python = checker.asked()
    assert python == "python 1.2"
    program.write_text("another")  # one that is no installed package goes by its file
    assert checker.asked() != [go, python] and checker.asked()[1] == python
    monkeypatch.delenv("CODE_INTEL_CHECKER")
    assert checker.asked() == []
