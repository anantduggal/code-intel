"""What stands at a place of a file, by the grammar that the build reads the file with: text or code, a member or a bare name, and what
the language itself says of it: a word of an import, a name that its function binds for itself, the end of an element."""

from __future__ import annotations

import functools
import re
from collections.abc import Iterator
from enum import Enum
from typing import TYPE_CHECKING, NamedTuple

from code_intel.mcp.code import _tree
from pipeline.ts_components import COMPONENT_EXTENSIONS
from pipeline.ts_file_walker import _TS_EXTENSIONS

if TYPE_CHECKING:
    from tree_sitter import Node

#: Languages in which a method is only reached through what it belongs to, so a bare name is never one: Go (specification,
#: Selectors), Rust (reference, Method call expressions and Paths), JavaScript and TypeScript (ECMA-262, Property Accessors). In Java,
#: Kotlin or C++ a method calls one of its own class by the bare name.
THROUGH_ITS_OWNER = frozenset({".go", ".rs", *_TS_EXTENSIONS})
#: How the grammars of these languages name a member: ``x.f``, ``x.#f``, a key ``f:``, and ``{ f } = x``.
_MEMBER = frozenset({"field_identifier", "property_identifier", "private_property_identifier", "shorthand_property_identifier_pattern"})
_CODE_IN_TEXT = ("interpolat", "substitution")  # code between the braces in a string, by the names of the grammars
_FIELD = frozenset({"field_declaration", "property_signature"})  # they declare a field, and put nothing into it
#: Where a text goes no further: a statement of its own, a docstring or ``"use strict"``, a type, the name of a module, a comparison.
_TAKES_IT_IN = frozenset({"expression_statement", "literal_type", "import_statement", "import_spec", "comparison_operator"})
_COMPARES = frozenset({"==", "===", "!=", "!=="})
_USE = frozenset({"use_declaration", "import_statement", "import_declaration"})  # statements that bring in names
_FUNCTIONS = frozenset(
    {
        *("function_definition", "lambda"),  # Python
        *("function_declaration", "generator_function_declaration", "function_expression", "arrow_function", "method_definition"),
        *("method_declaration", "func_literal"),  # Go
    }
)
#: What finds a local name by a string or hands all of them on (Python, Built-in Functions and Frame objects; ECMA-262, eval).
_ALL_NAMES = re.compile(rb"\b(?:(?:locals|vars|dir|eval|exec)\s*\(|f_locals\b)")

#: How the grammars name ``x.price`` where that can be a function. In Rust and Java ``x.price`` without a call is a field, and the function is
#: ``X::price`` (Rust reference, Field access expressions; Java specification, 15.13).
_LOOK_UP = frozenset({"attribute", "selector_expression", "member_expression", "scoped_identifier", "method_reference"})
#: The same for a path that goes on behind the name, ``price::Table``: there it is a module or a type.
_LOOK_INTO = _LOOK_UP | {"scoped_type_identifier", "subscript", "index_expression", "subscript_expression"}
#: What gives the value of a part of it on, so that the place around it says what becomes of that.
_GIVES_ON = frozenset(
    {
        *(
            "parenthesized_expression",
            "conditional_expression",
            "boolean_operator",
            "ternary_expression",
            "expression_list",
            "pattern_list",
        ),
        *("non_null_expression", "as_expression", "satisfies_expression"),
    }
)
#: What only looks at a value, runs it, runs over it or throws it away: a comparison, a condition, a text, ``@price``.
_ONLY_LOOKS = frozenset(
    {
        *("comparison_operator", "not_operator", "unary_operator", "binary_operator", "augmented_assignment", "interpolation"),  # Python
        *("elif_clause", "assert_statement", "for_in_clause", "with_item", "raise_statement", "decorator"),
        *("binary_expression", "augmented_assignment_expression", "update_expression", "template_substitution"),  # and TypeScript
        *("inc_statement", "dec_statement", "range_clause", "expression_switch_statement", "expression_case"),  # Go
        *(
            "if_statement",
            "while_statement",
            "for_statement",
            "for_in_statement",
            "do_statement",
            "expression_statement",
            "switch_statement",
        ),
    }
)
#: What each function has that holds no function: Python, Data model, Callable types; ECMA-262, Function Instances.
_SAYS_OF_A_FUNCTION = {"attribute": {"__name__", "__qualname__", "__doc__", "__module__"}, "member_expression": {"name", "length"}}


class Stands(Enum):
    TEXT = "text"  # in a string or a comment, also one that began lines above
    ALONE = "alone"  # a bare name, where the language reaches a method only through what it belongs to
    IMPORT = "import"  # a statement that brings the name in from another file, on any of its lines
    FIELD = "definition"  # where a type declares a field of the name
    CLOSES = "closes"  # the end of an element: its beginning is the use
    OF_THE_PAGE = "elsewhere"  # an element with a small letter: ``<main>``
    CODE = "code"  # anything else, and what the grammar cannot tell


class Home(NamedTuple):
    """The lines of the function in which a definition stands that only it can name."""

    first: int
    last: int


def node_at(source: bytes, extension: str, line: int, column: int, name: str) -> Node | None:
    tree = _tree(source, extension)
    return tree.descendant_for_point_range((line - 1, column), (line - 1, column + len(name.encode()))) if tree is not None else None


def _up(node: Node | None) -> Iterator[Node]:
    while node is not None:
        yield node
        node = node.parent


def stands_at(source: bytes, extension: str, line: int, column: int, name: str) -> Stands:
    """``line`` counts from 1, ``column`` in bytes from 0."""
    node = node_at(source, extension, line, column, name)
    if node is None:
        return Stands.CODE
    parent = around = node.parent
    kind, in_code, brings_in = _kind(node.type), False, False
    while True:  # up to the root, once: this is asked for thousands of places
        if not in_code:
            if kind is _Kind.TEXT:
                return Stands.TEXT
            if kind is _Kind.ERROR:
                return Stands.CODE
            in_code = kind is _Kind.CODE_IN_TEXT
        if around is None:
            break
        kind = _kind(around.type)
        brings_in = brings_in or kind is _Kind.USE or _hands_on_names(around)
        around = around.parent
    if parent is not None and parent.type.startswith("jsx_") and parent.child_by_field_name("name") == node and name[:1].islower():
        return Stands.OF_THE_PAGE  # JSX: such a name is never looked up among the program's own
    if parent is not None and parent.type == "jsx_closing_element":
        return Stands.CLOSES
    if brings_in:
        return Stands.IMPORT
    if parent is not None and parent.type in _FIELD and node in parent.children_by_field_name("name"):
        return Stands.FIELD
    if extension not in THROUGH_ITS_OWNER or node.type in _MEMBER or _is_behind(source, node):
        return Stands.CODE
    return Stands.ALONE


def under_a_decorator(source: bytes, extension: str) -> Iterator[tuple[str, int, str, int]]:
    """TypeScript: each class and each member under a decorator, by its name and the line where its own node begins, which is what the graph
    has, with the name and the line of the decorator."""
    tree = _tree(source, extension) if extension in _TS_EXTENSIONS and b"@" in source else None
    for at in re.finditer(rb"@(?:[\w$]+\s*\.\s*)*([\w$]+)", source) if tree is not None else ():
        node = tree.descendant_for_byte_range(at.start(), at.start() + 1) if tree is not None else None
        while node is not None and node.type != "decorator":
            node = node.parent
        if node is None or node.start_byte != at.start() or (around := node.parent) is None:  # in a text, or an address
            continue
        if around.type == "class_body":  # a method stands behind its decorators
            of = next(
                (part for part in around.children if part.start_byte > node.start_byte and part.type not in ("decorator", "comment")), None
            )
        else:  # a class and a field hold theirs, but for those that stand before ``export``
            of = around.child_by_field_name("declaration") or around
        name = of.child_by_field_name("name") if of is not None else None
        if of is not None and name is not None:
            yield (name.text or b"").decode(), of.start_point.row + 1, at[1].decode(), node.start_point.row + 1


def _words(source: bytes, within: Node, word: bytes) -> Iterator[Node]:
    """Every place in the code of ``within`` where the word stands, whatever the grammar takes it for; not in a string or a comment."""
    for m in re.compile(rb"(?<![\w$])" + re.escape(word) + rb"(?![\w$])").finditer(source, within.start_byte, within.end_byte):
        node = within.descendant_for_byte_range(m.start(), m.end())
        if node is not None and node.text == word and not _is_text(node):
            yield node


def can_be_given(source: bytes, extension: str, begin: int, end: int, *, by_members: bool = False) -> bool:
    """Whether these bytes stand in a text that the program can give to somebody: not in code, in a comment, in what a page only shows, in the name
    of a module, in a type, in a text that is only compared, ``kind === "done"``. ``by_members``: the name of a member can, too, ``client.orders``.
    Also where the grammar cannot tell, and in files without one, as those of Vue and Svelte."""
    tree = _tree(source, extension) if extension not in COMPONENT_EXTENSIONS else None
    node = tree.descendant_for_byte_range(begin, end) if tree is not None else None
    text: Node | None = None
    for around in _up(node):
        kind = _kind(around.type)
        if "comment" in around.type or around.type == "jsx_text":
            return False
        if kind is _Kind.TEXT:
            text = around
        elif text is None and kind is _Kind.ERROR:
            return True
        elif text is not None or kind is _Kind.CODE_IN_TEXT:
            break
    if text is None:
        return node is None or (by_members and node.type == "property_identifier")
    return _is_given_on(text)


def _is_given_on(text: Node) -> bool:
    """Whether a text is a value that goes on from where it stands."""
    holder = text.parent
    while holder is not None and holder.type == "parenthesized_expression":
        text, holder = holder, holder.parent
    if holder is None or holder.type in _TAKES_IT_IN or _word(holder.child_by_field_name("operator")) in _COMPARES:
        return False
    if holder.type == "switch_case":
        return holder.child_by_field_name("value") != text
    if holder.type == "export_statement":  # ``export { a } from "./done"``, but ``export default "done"``
        return holder.child_by_field_name("source") != text
    if holder.type == "arguments" and holder.parent is not None:
        return _word(holder.parent.child_by_field_name("function")) not in ("import", "require")
    return True


class _Kind(Enum):
    """What the type of a node says of the words in it."""

    ERROR = "error"
    CODE_IN_TEXT = "code in text"
    TEXT = "text"
    USE = "use"
    OTHER = "other"


@functools.cache
def _kind(node_type: str) -> _Kind:
    if node_type == "ERROR":
        return _Kind.ERROR
    if any(word in node_type for word in _CODE_IN_TEXT):
        return _Kind.CODE_IN_TEXT
    if "string" in node_type or "comment" in node_type or node_type == "jsx_text":
        return _Kind.TEXT
    return _Kind.USE if node_type in _USE else _Kind.OTHER


def _is_text(node: Node) -> bool:
    return "string" in node.type or "comment" in node.type or node.type == "jsx_text"


def _hands_on_names(node: Node) -> bool:
    """TypeScript: ``export { f } from "./f"``. Without ``from`` it gives out what the file has itself."""
    return node.type == "export_statement" and node.child_by_field_name("source") is not None


def names_a_module(node: Node | None) -> bool:
    """Whether the word at this node stands in the path of an import that says by name what it brings in, not by ``*`` nor as the module or its default:
    ``from a.f import x``, ``import { x } from "a/f"``, ``use a::f::x``, a package of Go. The language looks for a file or a package there,
    never for a function or a class."""
    inner = node
    for around in _up(node):
        if around.type == "import_from_statement":
            return around.child_by_field_name("module_name") == inner and not any(one.type == "wildcard_import" for one in around.children)
        if around.type == "import_statement" and inner is not None and inner.type in ("dotted_name", "aliased_import"):  # Python's
            return not any(child.type == "aliased_import" for child in around.named_children)
        if around.type == "import_spec":
            return inner == around.child_by_field_name("path")
        if around.type in ("import_statement", "export_statement"):
            return inner == around.child_by_field_name("source") and _brings_in_names(around)
        if around.type in ("scoped_use_list", "scoped_identifier") and around != node and inner == around.child_by_field_name("path"):
            return any(outer.type == "use_declaration" for outer in _up(around))
        inner = around
    return False


def _brings_in_names(statement: Node) -> bool:
    """TypeScript: ``import { a, b } from``, ``export { a } from``; none of them the default."""
    parts = [
        part for clause in statement.named_children for part in (clause.named_children if clause.type == "import_clause" else [clause])
    ]
    if sorted(part.type for part in parts) not in (["named_imports"], ["named_imports", "string"], ["export_clause", "string"]):
        return False
    return not any(_word(one.child_by_field_name("name")) == "default" for part in parts for one in part.named_children)


def home_of(tree: Node, source: bytes, first: int, last: int, name: str) -> Home | None:
    """Python and TypeScript: the function in which the definition of ``name`` on these lines stands, where it alone can name it, for nothing
    is done with it there but to call it: a function in a function. None for every other one, and where that cannot be told."""
    word = name.encode()
    defined = next((node for node in _defined_in(tree, first, last) if _is_named(node, word)), None) if name.isascii() else None
    if defined is None or defined.type not in ("function_definition", "function_declaration", "variable_declarator"):
        return None
    around = defined.parent
    while around is not None and around.type not in _FUNCTIONS:
        if around.type in ("decorated_definition", "class_definition", "class_body", "object", "pair", "program", "module"):
            return None
        around = around.parent
    if around is None or _ALL_NAMES.search(source, around.start_byte, around.end_byte):
        return None
    itself, words = defined.child_by_field_name("name"), [*_words(source, around, word)]
    if itself not in words or any(node != itself and not is_called(node) for node in words):
        return None
    return Home(around.start_point.row + 1, around.end_point.row + 1)


def is_called(node: Node) -> bool:
    """``f()``, by the bare name."""
    return node.parent is not None and node.parent.child_by_field_name("function") == node


def _defined_in(tree: Node, first: int, last: int) -> Iterator[Node]:
    """The nodes that begin on these lines, from the outside."""
    todo = [tree]
    while todo:
        node = todo.pop(0)
        if node.end_point.row + 1 < first or node.start_point.row + 1 > last:
            continue
        if first <= node.start_point.row + 1:
            yield node
        todo += node.children


def _is_named(node: Node, word: bytes) -> bool:
    """Whether the node gives the name to something, of whatever kind: a declaration, a key, the last part of what is assigned to."""
    for part in (node.child_by_field_name(field) for field in ("name", "key", "property", "left")):
        if part is not None and (part.text or b"").strip(b"\"'`").rpartition(b".")[2] == word:
            return True
    return False


def _word(node: Node | None) -> str:
    return (node.text or b"").decode(errors="replace") if node is not None else ""


def _is_behind(source: bytes, node: Node) -> bool:
    """Whether the name stands behind a dot or a path. In a macro of Rust the grammar has only words, so the text decides."""
    end = node.start_byte
    while source[end - 1 : end].isspace():
        end -= 1
    return source.endswith((b".", b"::"), 0, end)


def takes_the_member(node: Node | None) -> bool:
    """Whether what is found under the name at this node, on something else, goes anywhere: ``Box(x.price)``, ``return x.price``, ``y = x.price``, and in
    Python ``getattr(x, "price")`` in place of it (Built-in Functions). Not where it is called, set, compared or looked into. True where the
    grammar does not know the place."""
    if node is None:
        return True
    value = next((around for around in _up(node) if around.type in _LOOK_UP), None)
    if value is not None and value.type == "attribute" and value.child_by_field_name("attribute") is None:
        return False  # of Rust, ``#[price]``: that looks nothing up
    if value is None or value.end_byte != node.end_byte:
        value = _got_by_its_name(node)
    while value is not None and (around := value.parent) is not None:
        if around.type in _GIVES_ON or (
            around.type == "binary_expression" and _word(around.child_by_field_name("operator")) in ("||", "&&", "??")
        ):
            value = around
        elif around.type in ("assignment", "assignment_expression", "assignment_statement", "short_var_declaration"):
            return around.child_by_field_name("left") != value
        elif around.type == "unary_expression":
            return _word(around.child_by_field_name("operator")) == "&"  # Go: whoever has the address reads it there
        elif around.type in _LOOK_INTO:
            return (
                around.children[0] != value or _word(around.child_by_field_name("property")) == "bind"
            )  # ECMA-262, Function.prototype.bind
        else:
            return around.type not in _ONLY_LOOKS and not is_called(value)
    return False


def only_looks_at_it(node: Node | None) -> bool:
    """Whether the word of a function at this node, alone or behind what it belongs to, gives it to nobody: it is called, compared or decorates,
    or what is looked up on it is set, ``Price.displayName = "x"``, or thrown away, ``price.cache_clear()``. False for every other place, for
    there it can go on, also in what such a call gives: ``self.price = price.s(3)``."""
    value = next((around for around in _up(node) if around.type in _LOOK_UP), None)
    if value is None or node is None or value.end_byte != node.end_byte:
        value = node
    is_itself = True
    while value is not None and (around := value.parent) is not None:
        if around.type in ("attribute", "member_expression") and around.children[0] == value:
            asked = around.child_by_field_name("property") or around.child_by_field_name("attribute")
            if is_itself and _word(asked) in _SAYS_OF_A_FUNCTION[around.type]:
                return True
            is_itself = False
        elif (is_called(value) and around.type != "generic_function") or around.child_by_field_name("constructor") == value:
            if is_itself:
                return True  # it runs, and what it gives is something else
        elif around.type not in ("parenthesized_expression", "non_null_expression", "await", "await_expression"):
            compares = around.type == "binary_expression" and _word(around.child_by_field_name("operator")) in _COMPARES
            is_set = "assignment" in around.type and around.child_by_field_name("left") == value
            return compares or is_set or around.type in ("comparison_operator", "decorator", "expression_statement")
        value = around
    return False


def _got_by_its_name(node: Node) -> Node | None:
    """Python: ``getattr(x, "price")``, of the text in it."""
    call = next((around for around in _up(node) if around.type == "call"), None)
    return call if call is not None and _word(call.child_by_field_name("function")) == "getattr" else None
