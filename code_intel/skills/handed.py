"""Where a function or a class is handed on: whoever gets it there can run it and need not name it. The syntax tree says it of a place, and a line
is let go only where that is proven: what cannot be told stays."""

from __future__ import annotations

import functools
import re
from collections.abc import Collection, Iterator
from enum import Enum
from typing import TYPE_CHECKING

from code_intel.mcp.code import _reader, _tree
from code_intel.skills.grammar import _FUNCTIONS, _is_text, _up, _word, _words, node_at
from pipeline.ts_components import COMPONENT_EXTENSIONS

if TYPE_CHECKING:
    from tree_sitter import Node


class Goes(Enum):
    """What becomes of a value at a place."""

    ON = "on"  # somebody gets it
    A_PART = "a part"  # somebody gets what is looked up on it: ``one.total``
    CALLED = "called"  # it is run there. What it has can go to what it is called with, ``all.forEach(run)``, or be given back
    ELEMENT = "element"  # ``<F />``: who gets the element runs it
    TAKEN = "taken"  # no value stands there, but a name that the lines below use
    ASKED = "asked"  # it is given to ``isinstance`` and the like: only looked at, where that is Python's own
    NOT = "not"  # it is only looked at


_COMPARES = frozenset({"==", "===", "!=", "!==", "<", ">", "<=", ">=", "instanceof", "in", "typeof", "!", "void", "delete"})
#: The same as statements and expressions. Python's comparisons have no field for the operator.
_ONLY_LOOKS = frozenset(
    {
        *("comparison_operator", "not_operator", "if_clause"),
        *("raise_statement", "except_clause", "except_group_clause", "case_pattern", "class_pattern", "type_query"),
        "expression_statement",  # what stands there alone is thrown away
    }
)
_ASKS = frozenset({"isinstance", "issubclass", "callable"})  # Python, Built-in Functions
_CASES = frozenset({"switch_statement", "switch_case", "expression_switch_statement", "expression_case"})
#: Around one value, or several of which each goes where all go.
_AROUND_ONE = frozenset(
    {
        *("parenthesized_expression", "expression_list", "tuple", "as_pattern", "await_expression", "await"),
        *("as_expression", "satisfies_expression", "non_null_expression", "instantiation_expression", "generic_function"),
    }
)
#: ``shop.F``: what stands behind the last dot is the value.
_OF_ANOTHER = frozenset(
    {
        *("member_expression", "attribute", "selector_expression", "field_expression", "field_access", "navigation_expression"),
        *("scoped_identifier", "nested_identifier", "dotted_name"),
    }
)
_ELEMENTS = frozenset({"jsx_opening_element", "jsx_self_closing_element", "jsx_closing_element"})
_CALLS = frozenset({"call_expression", "call", "new_expression", "method_invocation"})
#: They name something of their own: ``function F``, ``f(F=x)``.
_NAMES_ITS_OWN = frozenset(
    {*_FUNCTIONS, "function_signature", "class_definition", "class_declaration", "abstract_class_declaration", "keyword_argument"}
)
_PARAMETERS = frozenset({"formal_parameters", "parameters", "lambda_parameters"})
#: What stands in the first of its fields is a name for what stands in the others.
_TAKES = frozenset(
    {
        *("variable_declarator", "var_spec", "short_var_declaration", "let_declaration", "named_expression"),
        *("assignment_expression", "assignment", "augmented_assignment", "augmented_assignment_expression", "assignment_statement"),
        *("for_statement", "for_in_statement", "for_in_clause", "range_clause"),
        *("required_parameter", "optional_parameter", "default_parameter", "typed_default_parameter", "parameter_declaration"),
        *("object_assignment_pattern", "assignment_pattern"),
    }
)
_LISTS_NAMES = frozenset(
    {
        *("object_pattern", "array_pattern", "rest_pattern", "pattern_list", "tuple_pattern", "list_pattern"),
        *_PARAMETERS,
    }
)
#: What stands between a name in a pattern and the declaration or the parameters that give it a value.
_HOLDS_A_PATTERN = frozenset(
    {
        *_LISTS_NAMES,
        *("pair_pattern", "object_assignment_pattern", "assignment_pattern", "variable_declarator", "lexical_declaration"),
        *("required_parameter", "optional_parameter", "default_parameter", "typed_default_parameter"),
    }
)
_NAME_FIELDS = ("name", "pattern", "left")


def reads_all_of(extension: str) -> bool:
    """Whether a grammar reads such a file from its first line to its last. In a component of Vue or Svelte it does not."""
    return extension not in COMPONENT_EXTENSIONS and _reader(extension) is not None


def names_go_on(source: bytes, extension: str, line: int, row: bytes, names: Collection[str]) -> bool | None:
    """Whether a line hands on what these names stand for in this file; None if none of them stands there. ``row``: the line, ``line`` counts
    from 1."""
    tree = _tree(source, extension)
    found = [
        node
        for name in names
        for at in re.finditer(rb"(?<![\w$])" + re.escape(name.encode()) + rb"(?![\w$])", row)
        if (node := node_at(source, extension, line, at.start(), name)) is not None and not _nobody_reads(node)
    ]
    if tree is None or not found:
        return None
    if any(_is_text(node) for node in found):  # ``getattr(shop, "price")``: who looks it up by its name can hand it on
        return True
    goes = ((_goes_in(source, extension, node), node) for node in found)
    return any(how in (Goes.ON, Goes.ELEMENT) or (how is Goes.TAKEN and _goes_on_from(source, extension, tree, node)) for how, node in goes)


def _nobody_reads(node: Node) -> bool:
    """No code gets such a text: a comment, what stands between two tags."""
    return "comment" in node.type or node.type == "jsx_text"


def word_goes(source: bytes, extension: str, line: int, column: int, names: Collection[str]) -> Goes:
    """What becomes of the word at the place of a link, in bytes from 0, where that is none of these names: it has something that was made with
    what they stand for."""
    word = node_at(source, extension, line, column, "")
    if word is None:
        return Goes.ON
    return Goes.NOT if _word(word) in names else _goes_in(source, extension, word)


def _goes_in(source: bytes, extension: str, value: Node) -> Goes:
    how = _goes(value)
    return how if how is not Goes.ASKED else Goes.NOT if _asks_as_python_does(source, extension) else Goes.ON


@functools.lru_cache(maxsize=16)
def _asks_as_python_does(source: bytes, extension: str) -> bool:
    """Whether ``isinstance`` and the others of ``_ASKS`` are Python's own in this file: each stands only where it is called, and no ``import *``
    can bring another."""
    tree = _tree(source, extension)
    if tree is None or re.search(rb"\bimport\s*\*", source):
        return False
    each = (node for name in _ASKS for node in _words(source, tree, name.encode()))
    return all(
        node.parent is not None and node.parent.type == "call" and node.parent.child_by_field_name("function") == node for node in each
    )


def _goes(value: Node) -> Goes:
    if value.type == "shorthand_property_identifier_pattern":
        return Goes.TAKEN
    so_far = Goes.ON
    while (around := value.parent) is not None:
        operator = _word(around.child_by_field_name("operator"))
        if around.type in _OF_ANOTHER:
            if around.named_children[-1] != value:  # ``F.name``
                run = around.parent
                if around.named_children[-1].text == b"bind" and run is not None and run.child_by_field_name("function") == around:
                    around = run  # ``F.bind(x)`` is F again
                else:
                    so_far = Goes.A_PART
        elif value.type == "property_identifier":  # ``{ F: x }``, ``<A F={x} />``
            return Goes.TAKEN if around.type == "pair_pattern" else Goes.NOT
        elif around.type in _ELEMENTS and around.child_by_field_name("name") == value:
            return Goes.ELEMENT if so_far is Goes.ON else so_far
        elif operator in ("&&", "and"):
            if around.child_by_field_name("left") == value:  # what goes on from there is what stands behind it, or nothing
                return Goes.NOT
        elif operator in _COMPARES or around.type in _ONLY_LOOKS or _is_tested(around, value):
            return Goes.NOT
        elif _is_asked_for(around):
            return Goes.ASKED
        elif _is_run(around, value):
            return Goes.CALLED
        elif around.type in _NAMES_ITS_OWN and around.child_by_field_name("name") == value:
            return Goes.NOT
        elif around.type in _LISTS_NAMES or (around.type in _TAKES and _is_in(value, around, _NAME_FIELDS)):
            return Goes.TAKEN if so_far is Goes.ON else so_far  # what is set on it, ``one.each = run``, can get it
        elif operator not in ("||", "??", "or") and around.type not in _AROUND_ONE:
            break
        value = around
    return so_far


def _is_in(value: Node, around: Node, fields: Collection[str]) -> bool:
    return any(around.child_by_field_name(field) == value for field in fields)


def _is_tested(around: Node, value: Node) -> bool:
    if around.type == "conditional_expression" and around.child_by_field_name("condition") is None:  # Python: ``a if F else b``
        return around.named_children[1] == value
    return _is_in(value, around, ("value",) if around.type in _CASES else ("condition",))


def _is_run(around: Node, value: Node) -> bool:
    if around.type == "decorator":  # it is called with what stands below it
        return True
    if around.type == "call_expression" and around.child_by_field_name("function") is None:  # Kotlin has no name for that part
        return around.named_children[0] == value
    return around.type in _CALLS and _is_in(value, around, ("function", "constructor", "name"))


def _is_asked_for(around: Node) -> bool:
    """``isinstance(x, F)``"""
    run = around.parent
    return around.type == "argument_list" and run is not None and run.type == "call" and _word(run.child_by_field_name("function")) in _ASKS


def _goes_on_from(source: bytes, extension: str, tree: Node, name: Node) -> bool:
    """Whether a name that is taken out of something, ``const { F } = shop``, ``const { F: name } = shop``, ``function a({ F })``, goes on from a line
    below. That line can have no link of its own. Of any other than a constant and a parameter it cannot be told: it can be set somewhere else."""
    if name.type == "property_identifier" and name.parent is not None:
        taken = name.parent.child_by_field_name("value")
        names = list(_leaves(taken)) if taken is not None else []
    else:
        names = [name]
    scope = declared = None
    for scope in _up(name.parent):
        if scope.type == "export_statement" or (declared is None and scope.type not in _HOLDS_A_PATTERN):
            return True
        if scope.type in ("lexical_declaration", *_PARAMETERS):
            declared = declared or scope
        if scope.type in _FUNCTIONS or scope.type == "function_signature" or (scope.type == "statement_block" and declared is not None):
            break
    if scope is None or declared is None or not names or _word(declared.child_by_field_name("kind")) not in ("const", ""):
        return True
    return any(
        _goes_in(source, extension, node) in (Goes.ON, Goes.ELEMENT)
        for one in names
        for node in _words(source, scope, one.text or b"")
        if node.start_byte != one.start_byte
    )


def _leaves(node: Node) -> Iterator[Node]:
    if node.type in ("identifier", "shorthand_property_identifier_pattern"):
        yield node
    for child in node.named_children:
        yield from _leaves(child)
