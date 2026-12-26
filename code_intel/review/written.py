"""Where a name on a line is certainly a variable of that name, in a file of another language than Python, and so no use of what was removed.

A word in a line says none of that. ``const untracked = ignored.concat(more)`` has the name of a method that went, and uses nothing of it. The
syntax tree of the line tells two things for certain: that a plain name is bound there (a declaration, a parameter, an assignment), and that it
stands there bare, which is no method in a language that reaches one only through something, if the file binds the name. In Rust a third: ``x.name``
is a field and ``x.name()`` a method, never the other one, nor a function. All else is :attr:`Does.OTHER`: behind a dot elsewhere, a
key, a pattern that takes a property, a text, and any form that is not known here. (Python: :mod:`code_intel.review.py_names`.)
"""

from __future__ import annotations

import functools
import importlib
import re
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any

from tree_sitter import Language, Parser

from pipeline.languages import load_plugins
from pipeline.ts_parser import _TS_GRAMMAR_EXTENSIONS, TS_LANGUAGE, TSX_LANGUAGE, parse_file


class Does(StrEnum):
    BOUND = "bound"
    READ = "read"  # bare
    NOTED = "noted"  # in a comment
    FIELD = "field"  # in Rust, behind a dot and not called: only a field stands there
    CALLED = "called"  # in Rust, behind a dot and called: only a method does
    OTHER = "other"


#: The languages, by plug-in, in which a method is reached through something alone. Java, Kotlin and C++ call their own ones bare.
ONLY_BEHIND = frozenset({"typescript", "go", "rust"})
#: How the grammars call a plain name.
_PLAIN = frozenset({"identifier", "simple_identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern"})
#: What a name goes up through to what binds it: ``const { a: [name] } = ...``.
_THROUGH = frozenset(
    "object_pattern array_pattern rest_pattern pair_pattern.value assignment_pattern.left object_assignment_pattern.left expression_list "
    "tuple_pattern slice_pattern mut_pattern ref_pattern reference_pattern tuple_struct_pattern or_pattern captured_pattern field_pattern "
    "struct_pattern multi_variable_declaration pointer_declarator.declarator array_declarator.declarator reference_declarator "
    "init_declarator.declarator parenthesized_declarator structured_binding_declarator match_pattern".split()
)
#: Where a variable is bound, or a function declared: a node, with the place that the name has in it.
_BINDS = frozenset(
    # TypeScript and JavaScript. Not the default name of an import: that can be the removed one
    "variable_declarator.name assignment_expression.left augmented_assignment_expression.left required_parameter.pattern "
    "optional_parameter.pattern formal_parameters arrow_function.parameter for_in_statement.left catch_clause.parameter "
    "function_declaration.name function_expression.name generator_function_declaration.name import_specifier.alias namespace_import "
    # Go
    "short_var_declaration.left assignment_statement.left var_spec.name const_spec.name parameter_declaration.name "
    "variadic_parameter_declaration.name range_clause.left receive_statement.left type_switch_statement.alias "
    # Rust
    "let_declaration.pattern compound_assignment_expr.left parameter.pattern closure_parameters for_expression.pattern let_condition.pattern "
    "match_arm.pattern function_item.name const_item.name static_item.name use_as_clause.alias "
    # Java, Kotlin, C and C++
    "formal_parameter.name enhanced_for_statement.name catch_formal_parameter.name lambda_expression.parameters inferred_parameters "
    "resource.name parameter variable_declaration assignment.left class_parameter declaration.declarator parameter_declaration.declarator "
    "for_range_loop.declarator function_declarator.declarator".split()
)


def does(path: str, source: str, name: str) -> dict[int, set[Does]] | None:
    """What *name* does on each line of a file that has it as a word; None for a language without a grammar here."""
    language = _grammar(path)
    if language is None:
        return None
    in_rust = language_of(path) == "rust"
    word = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)")
    out: dict[int, set[Does]] = {}
    stack = [Parser(language).parse(source.encode()).root_node]
    while stack:
        node = stack.pop()
        stack.extend(node.children)
        if node.child_count:
            continue
        text = (node.text or b"").decode("utf-8", errors="replace")
        what = {Does.NOTED} if "comment" in node.type else _what(node, in_rust) if text == name else {Does.OTHER}
        for n, part in enumerate(text.split("\n")):
            if word.search(part):
                out.setdefault(node.start_point[0] + 1 + n, set()).update(what)
    binds = any(Does.BOUND in what for what in out.values())
    # a bare name can be the member itself where the file takes it out of an object, or has it from elsewhere
    if not binds or any({Does.BOUND, Does.OTHER} <= what for what in out.values()):
        return {line: {Does.OTHER if one is Does.READ else one for one in what} for line, what in out.items()}
    return out


def said_in(path: str, source: str) -> list[tuple[int, object]] | None:
    """The syntax tree of a file as its words and what they stand in, without blanks and line breaks; None where no grammar reads it, or not without
    an error. Two that are equal say the same in another layout. A comment is a word, too: ``//go:build`` and ``# type: ignore`` are some."""
    grammar = _grammar(path)
    if grammar is None:
        return None
    root = Parser(grammar).parse(source.encode()).root_node
    if root.has_error:
        return None
    out, stack = list[tuple[int, object]](), [root]
    while stack:
        node = stack.pop()
        words = b" ".join((node.text or b"").split()) if "comment" in node.type else node.text
        out.append((node.child_count, node.type if node.child_count else words))
        stack.extend(reversed(node.children))
    return out


def declared(path: str, source: str, line: int, name: str) -> tuple[frozenset[str], str] | None:
    """How the first member or function *name* from *line* on of a TypeScript file is declared, apart from its name and its body: the words that stand with it
    (``private``, ``static``, ``async``, ``get``), and its type parameters, its parameters and what it gives back. A variable has those of the
    function that it holds."""
    found: Any = None
    stack = [parse_file(path, source.encode()).tree.root_node]
    while stack:
        node = stack.pop()
        stack.extend(node.children)
        named = node.child_by_field_name("name")
        if (
            named is not None
            and named.text == name.encode()
            and named.start_point[0] + 1 >= line
            and (found is None or node.start_byte < found.start_byte)
        ):
            found = node
    if found is None:
        return None
    held = found.child_by_field_name("value")
    made = held if held is not None and held.child_by_field_name("parameters") is not None else found
    words = {(c.text or b"").decode() for one in (found, made) for c in one.children if not c.is_named or c.type.endswith("_modifier")}
    called = [made.child_by_field_name(part) for part in ("type_parameters", "parameters", "return_type")]
    text = b" ".join(part.text or b"" for part in called if part is not None).decode("utf-8", errors="replace")
    return frozenset(w for w in words if w.isalpha() or w == "*"), "".join(text.split())


def language_of(path: str) -> str:
    """The id of the plug-in that reads the file, "" for none."""
    suffix = PurePosixPath(path).suffix
    return next((plugin.id for plugin in load_plugins() if suffix in plugin.extensions), "")


def _grammar(path: str) -> Any:
    suffix = PurePosixPath(path).suffix
    if (plugin := language_of(path)) == "typescript":
        return TS_LANGUAGE if suffix in _TS_GRAMMAR_EXTENSIONS else TSX_LANGUAGE
    module = next((getattr(p, "grammar_module", None) for p in load_plugins() if p.id == plugin), None)
    return _language(module) if module is not None else None


@functools.cache
def _language(module: str) -> Language:
    return Language(importlib.import_module(module).language())


def _what(node: Any, in_rust: bool) -> set[Does]:
    above = node
    while (above := above.parent) is not None:
        if above.type == "ERROR":
            return {Does.OTHER}
    if in_rust and node.type == "field_identifier" and node.parent.type == "field_expression":
        around = node.parent.parent
        called = around.type == "generic_function" or (around.type == "call_expression" and _field(around, node.parent) == "function")
        return {Does.CALLED if called else Does.FIELD}
    before = node.prev_sibling
    while before is not None and "comment" in before.type:
        before = before.prev_sibling
    if node.type not in _PLAIN or (before is not None and before.type in (".", "::", "?.", "->")):
        return {Does.OTHER}
    # ``const { name } = x`` takes ``x.name``, and binds it; so does ``import { name } from "x"``, which can be one that was taken out there
    if node.type == "shorthand_property_identifier_pattern" or node.parent.type in ("import_clause", "use_list"):
        return {Does.BOUND, Does.OTHER}
    if node.parent.type == "import_specifier" and _field(node.parent, node) == "name":
        return {Does.OTHER} if node.parent.child_by_field_name("alias") else {Does.BOUND, Does.OTHER}
    while (parent := node.parent) is not None:
        place = f"{parent.type}.{_field(parent, node)}".rstrip(".")
        if place in _BINDS or parent.type in _BINDS:
            return {Does.BOUND}
        if place not in _THROUGH and parent.type not in _THROUGH:
            break
        node = parent
    return {Does.READ}


def _field(parent: Any, child: Any) -> str:
    return next((parent.field_name_for_child(n) or "" for n, c in enumerate(parent.children) if c.id == child.id), "")
