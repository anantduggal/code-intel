"""What a language's own type checker says of the names in the code: which declaration each of them leads to.

The checker says no more than that. Whether a name is called, read or set, and by whom, is known from the syntax tree, so the call
tracers ask :class:`Answers` for the place of a name and make the links themselves. Where it says nothing they go on by their own
rules, and without a checker the graph is what it was.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import os
import re
import sysconfig
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph

#: ``resolution_tier`` of a link that the checker gave.
TIER = "checker"
_RUN = frozenset({NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS})


#: An expression: the line and column where it starts, and where it ends, as in :class:`Declaration`.
Span = tuple[int, int, int, int]


class Declaration(NamedTuple):
    """The place of a declared name: ``line`` from 1, ``column`` from 0 in UTF-8 bytes, as tree-sitter's ``start_point``. ``line`` 0:
    only its full name is known."""

    file: str
    line: int
    column: int
    qualified: str = ""  # its name in full in that file (``Cart.total``), where the checker gives it
    everywhere: bool = True  # False: only in some builds or platforms, so a link to it is possible, never certain


@dataclass
class Answers:
    """What the checker says of every used name: (file, line, column of the name) -> its declarations. None there: it says
    nothing. Empty: it says that the declaration is outside the repository."""

    places: Mapping[tuple[str, int, int], Sequence[Declaration]] = field(default_factory=dict)

    def at(self, file: str, line: int, column: int) -> Sequence[Declaration] | None:
        return self.places.get((file, line, column))

    def called(self, file: str, span: Span, later: bool = False) -> Sequence[Declaration] | None:
        """What the call expression at ``span`` can run, or an attribute that is taken there without a call, where the checker says that
        beside where the name leads: each part of a union has its own. ``later``: what a call of the attribute's value runs (``run = x.run;
        run()``), which for a property is not the property. A declaration that is only one of several, one outside among them, is not
        ``everywhere``."""
        return None


def wanted() -> bool:
    """Whether a build asks the checkers (``CODE_INTEL_CHECKER=1``)."""
    return os.environ.get("CODE_INTEL_CHECKER") == "1"


def native_program(language: str) -> Path | None:
    """The checker of a language that was installed with code-intel; None where there is none for this platform. Never one from
    the PATH, which may be of another version, and never the project's own, which is code of the project."""
    if language == "python":
        program = Path(sysconfig.get_path("scripts"), f"pyrefly{sysconfig.get_config_var('EXE') or ''}")
    elif importlib.util.find_spec(package := f"code_intel_{language}") is not None:
        program = Path(importlib.import_module(package).PROGRAM)
    else:
        return None
    return program if program.is_file() else None


def asked() -> list[str]:
    """The checkers that a build asks now, each with its version: a stored graph holds what those of its own build said."""
    from pipeline.languages import load_plugins  # the plug-ins import this module

    if not wanted():
        return []
    programs = ((plugin.id, native_program(plugin.id)) for plugin in load_plugins())
    return sorted(f"{language} {_version(language, program)}" for language, program in programs if program is not None)


def note_answer(graph: KnowledgeGraph, language: str, answers: Answers | None) -> None:
    """Keep in the graph whether the checker of a language that was asked has answered."""
    graph.set_answered(language, answers is not None or native_program(language) is None)


def answered(graph: KnowledgeGraph) -> list[str]:
    """Those of ``asked`` whose answers the graph holds. A checker that was ended before it had answered is not among them, so the
    next build asks it again, though no file has changed."""
    return [said for said in asked() if said.partition(" ")[0] not in graph.unanswered]


def unanswered(graph: KnowledgeGraph) -> list[str]:
    """Those of ``asked`` that gave no answer when the graph was made."""
    return [said for said in asked() if said.partition(" ")[0] in graph.unanswered]


def _version(language: str, program: Path) -> str:
    """By the installed package, without a start of the program; for one that is no package (a checkout), by its file."""
    try:
        return importlib.metadata.version("pyrefly" if language == "python" else f"code_intel_{language}")
    except importlib.metadata.PackageNotFoundError:
        found = program.stat()
        return f"{found.st_size} {found.st_mtime_ns}"


def symbol_at(graph: KnowledgeGraph, source: Callable[[str], bytes]) -> Callable[[Declaration], str | None]:
    """The function, method or class of the graph that a declaration is: the one that starts on its line and has the name that
    stands at its column in ``source(file)`` (a parameter can stand on that line too), else the one of its full name in the file
    (another ``@overload``, the other branch of an ``if``). None: the graph has no symbol for it."""
    by_line: dict[tuple[str, int], list[tuple[bytes, str]]] = {}
    for node in graph.iter_nodes():
        if node.kind in _RUN and node.start_line is not None:
            name = node.id.rsplit(":", 2)[1].rpartition(".")[2].encode()
            by_line.setdefault((node.file_path, node.start_line), []).append((name, node.id))
    lines: dict[str, list[bytes]] = {}

    def find(declared: Declaration) -> str | None:
        here = by_line.get((declared.file, declared.line), ())
        if here:
            text = lines.setdefault(declared.file, source(declared.file).split(b"\n"))[declared.line - 1][declared.column :]
            found = next((node_id for name, node_id in here if re.match(re.escape(name) + rb"(?!\w)", text)), None)
            if found is not None:
                return found
        named = (f"{declared.file}:{declared.qualified}:{kind}" for kind in _RUN) if declared.qualified else ()
        return next((node_id for node_id in named if graph.get_node(node_id) is not None), None)

    return find
