"""Call tracing: model."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple, TypeVar

import tree_sitter_python
from tree_sitter import Language
from tree_sitter import Node as SyntaxNode

from code_intel.constants import TYPING_ONLY, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node, is_property
from pipeline.checker import Span

logger = logging.getLogger("pipeline.call_tracer")


_T = TypeVar("_T")


#: What an answer may be, whether that is unsure, the files read, the types of no project class beside it (``_ClassResolver.beside``).
_Kept = tuple[list[Any], bool, frozenset[str], frozenset[str]]


_Slot = tuple[str, int]  # the place of a base in the list of a class


#: Whether a value is of just the class it has: None, it is declared to be of it; else yes, unless a class below one of these has a
#: member of its own by the name (``_ClassResolver.exact``).
_Exact = frozenset[tuple[str, str]] | None


_SURELY: _Exact = frozenset()


#: What calling a value runs, the class that this depends on, and ``exact`` of its object; no class where nothing does.
_Called = tuple[str, str | None, _Exact]


_NO_NODE = ""  # what a call of a lambda runs


#: A hint with the file, the class and the scope to read it in.
_Read = tuple[tuple[str, str], str, str | None, dict[str, tuple[str, str]] | None]


_NO_NAME = "<call>"  # ``call_name`` of a call of what another expression gives (``make()()``)


PY_LANGUAGE = Language(tree_sitter_python.language())


# Regex to extract type annotation from __init__ parameter: `name: SomeType`
_PARAM_TYPE_RE = re.compile(r"(\w+)\s*:\s*([A-Za-z_]\w*)")


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class RawCall:
    """A single call expression extracted from a function/method body."""

    caller_node_id: str  # Node ID of enclosing function/method
    caller_file: str  # file_path of source file
    call_name: str  # Resolved callable name
    call_line: int  # 1-indexed source line
    call_type: str  # "simple", "self_method", "self_attr_method", "attribute", "path" (``"shop.cart.total"``, as text; whole in receiver), "named" (``"total"``, as text), "own_class" (``type(self)()``)
    arg_count: int  # Number of arguments at the call site
    receiver: str | None  # For attribute calls: object name
    attr_chain: list[str] | None  # For self.client.method: ["client", "method"]
    enclosing_class_id: str | None  # If inside a method, the class node ID
    via_alias: str | None = None  # Local alias the call went through (``f = obj.m; f()``)
    one_of: bool = False  # ... which can hold something else there, too
    as_value: bool = False  # The name is read, not called: a REFERENCES edge, or a property's read
    local_names: frozenset[str] = frozenset()  # Names bound in the caller's own scope (not by import)
    local_imports: frozenset[str] = frozenset()  # Names bound by imports inside the caller
    defaults: Mapping[str, str] = field(default_factory=dict)  # Parameter -> the name that it stands for by default (``_named_defaults``)
    receiver_hint: tuple[str, str] | None = None  # (how, type text) known for ``receiver``
    file_defs: frozenset[str] = frozenset()  # Non-method def/class names anywhere in the file, never imported there
    recursive: bool = False  # An independent proof that this read names its own function.
    scope_hints: dict[str, tuple[str, str]] | None = None  # Known types of names in the caller's scope
    local_defs: dict[str, str] | None = None  # Nested defs and classes visible from the caller: name -> node
    on_own: bool = False  # The receiver is proven to be the method's own object, or its class (``_own_object``)
    at: tuple[int, int] | None = None  # The place of the called name: line from 1, column from 0 in bytes
    value_at: tuple[int, int] | None = None  # The place of the value, for a method that Python itself calls on it: no name is written there
    span: Span | None = None  # The whole call expression; of an attribute that is taken without a call, its own (``x.run``)
    unread: bool = False  # Our rules cannot tell what it is called on (``(a or b).run()``): only a checker can
    for_def: str | None = None  # The def or class whose decorators or header the call is in: it runs with that statement
    no_type_if: tuple[tuple[str, str], ...] = ()  # For a name in an annotation: see ``_names_in_type``
    postponed: bool = False  # Nothing calls it here: in an annotation the file does not evaluate, or in a type alias's value
    written: tuple[int, int] | None = None  # The place of the variable, for a call through one: ``at`` is that of its value
    also_at: tuple[tuple[int, int], ...] = ()  # ... and the other places that give it the same words: ``run = x.run`` in two branches
    call_at: tuple[int, int] | None = None  # Where the call's name is written, the column in characters; None where none is
    sets: str | None = None  # What the place sets the attribute to, as it is written (``cart.size = 4``, ``+= 1``)
    only_sets: bool = False  # ... and it takes no value there: a field's link, the setter or deleter of a property, or a use of what a module holds (``lib.LIMIT = 9``)
    as_base: bool = False  # The name is read as what a class is based on
    read_in: str | None = (
        None  # For a name in the decorators or the header of the caller, or in the value of a constant: whose names it is read with
    )
    guarded: bool = False  # ``receiver_hint`` is what a guard around the call says (``isinstance``)
    ordinary_hint: tuple[str, str] | None = None  # what the receiver expression says without the check
    ordinary_guard_at: tuple[SyntaxNode, bytes] | None = None
    ordinary_guard_steps: tuple[tuple[str, str], ...] = ()
    text_methods: tuple[str, ...] = ()  # the hooks an implicit text conversion can fall back through
    sets_own: bool = False  # A bare name is set (``global LIMIT; LIMIT = 4``): that of the file itself, whatever an import gave it before


#: Before a name that is asked for as a field of a class, not as a method: no name in Python begins so.
_FIELD = "="


def _is_typing_only(graph: KnowledgeGraph, method: str) -> bool:
    node = graph.get_node(method)
    return node is not None and TYPING_ONLY in (node.metadata or {})


_USED = frozenset({NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS, NodeKind.CONSTANT})


class _Named(NamedTuple):
    """The names of the repository: those that a bare name can mean, and all, those of a member after a dot too."""

    alone: frozenset[bytes]
    all: frozenset[bytes]


def _is_property(node: Node | None) -> bool:
    """Whether *node* is read as an attribute."""
    return node is not None and is_property(node.decorators)


_CheckedSlot = tuple[list[tuple[str, str] | None], list[tuple[int, tuple[str, str] | None]]]
