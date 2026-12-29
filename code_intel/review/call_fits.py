"""Whether a call still fits what is declared, by how many arguments it gives and to which parameters: TypeScript/JavaScript, Rust and Java.

Both sides are asked: what the declaration took before and what it takes now. Nobody can tell where a call spreads a list, where a name has several
signatures, where a constant has a type of its own that says how it is called, or where what is missing may be ``void``. JavaScript runs whatever is
given, so there nothing breaks by a count: the parameter gets nothing.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator
from dataclasses import dataclass
from functools import cached_property
from pathlib import PurePosixPath
from typing import Any

from tree_sitter import Node

from code_intel.review.heads import _declaration, _functions, function_type
from code_intel.review.parameters import JS, TS, parameters_of
from code_intel.review.ts_types import Types
from code_intel.review.wording import COMMENTS, says
from pipeline.languages.ts_calls import _is_required, _is_rest, _rest_elements, _takes_count
from pipeline.ts_scopes import parameters as ts_parameters

READ = TS | JS | {".rs", ".java"}
#: What is a value by itself, and never ``undefined`` (TypeScript), as what an operator gives, but for these
_VALUES = frozenset({"number", "string", "template_string", "true", "false", "null", "regex", "array", "object", "new_expression"})
_FUNCTIONS = frozenset({"arrow_function", "function_expression"})
_GIVES_ONE_SIDE = frozenset({"&&", "||", "??", "void"})
_MOST = 64  # parameters


def minimum_arguments(parameters: list[Node], *, override: bool = False) -> int:
    """A default before a required argument still takes a slot. Only fixed tuple elements require arguments."""
    least = max((i + 1 for i, p in enumerate(parameters) if _is_required(p)), default=0)
    if not parameters or not _is_rest(parameters[-1]):
        return least
    required = 0
    for element in _rest_elements(parameters[-1]) or ():
        if element.type == "rest_type" or any(child.type == "rest_pattern" for child in element.named_children):
            # Signature comparison expands only the fixed prefix. An actual call must also supply the fixed suffix.
            if override:
                break
        elif element.type not in ("optional_type", "optional_parameter"):
            required += 1
    return len(parameters) - 1 + required if required else least


@dataclass(frozen=True)
class Given:
    """A call: how many arguments it gives, and the lines that it stands on."""

    count: int
    first: int
    last: int
    spreads: bool
    is_unread: bool  # Rust: in a macro, where the commas of its arguments can be of something else
    by_type: bool  # Rust: ``Cart::fill(&cart, 1)`` gives the receiver as well
    something: frozenset[int] = frozenset()  # the places of the arguments that are surely not ``undefined``, as they are written there
    types: int = 0  # TypeScript: how many type arguments it writes, ``price<Row>(1)``


class Declared:
    """What a function, a method or a constructor takes."""

    def __init__(self, path: str, node: Any, function: Any) -> None:
        self.suffix, self.node, self.function = PurePosixPath(path).suffix, node, function

    @cached_property
    def receiver(self) -> tuple[str, ...]:
        """Rust's ``self``, however it is taken."""
        return next((says(p) for p in self._all if _is_receiver(p)), ())

    @cached_property
    def _all(self) -> list[Any]:
        listed = self.function.child_by_field_name("parameters")
        return (
            [p for p in listed.named_children if p.type not in (*COMMENTS, "attribute_item", "receiver_parameter")]
            if listed is not None
            else []
        )

    @cached_property
    def parameters(self) -> list[Any]:
        return list(ts_parameters(self.function)) if self.suffix in TS | JS else [p for p in self._all if not _is_receiver(p)]

    @cached_property
    def is_typed(self) -> bool:
        """Whether a type that is written on the constant says how it is called."""
        return self.node.type == "variable_declarator" and self.node.child_by_field_name("type") is not None

    @cached_property
    def signatures(self) -> list[Declared]:
        """TypeScript: those that a call can mean where the name has several. The one with the body is none of them
        (https://www.typescriptlang.org/docs/handbook/2/functions.html, "Overload Signatures and the Implementation Signature")."""
        if self.suffix not in TS:
            return []
        around = self.node
        while around.parent is not None and around.parent.type == "export_statement":
            around = around.parent
        named = _name(self.node)
        beside = [n.child_by_field_name("declaration") or n for n in around.parent.named_children] if around.parent is not None else []
        same = [n for n in beside if _name(n) == named and n.child_by_field_name("parameters") is not None]
        return [Declared(f"_{self.suffix}", n, n) for n in same if n.child_by_field_name("body") is None] if len(same) > 1 else []

    @cached_property
    def takes_each(self) -> list[tuple[tuple[str, ...], tuple[str, ...]]]:
        """Its parameters without their names."""
        return [(one.type, one.rest) for one in parameters_of(f"_{self.suffix}", self.function) or []]

    @cached_property
    def beside(self) -> tuple[str, ...]:
        """What its signature says beside the parameters: the type of its result, its bounds."""
        return says(self.function, {n.id for field in ("parameters", "body") for n in self.function.children_by_field_name(field)})

    @cached_property
    def _least(self) -> int:
        return minimum_arguments(self.parameters)

    def takes(self, count: int) -> bool:
        if self.suffix in TS | JS:
            return count >= self._least and _takes_count(self.function, count)
        if self.parameters and self.parameters[-1].type in ("spread_parameter", "variadic_parameter"):
            return count >= len(self.parameters) - 1
        return count == len(self.parameters)

    def has_place(self, index: int) -> bool:
        """Whether an argument of a call goes anywhere there."""
        return any(self.takes(n) for n in range(index + 1, _MOST))

    def in_words(self) -> str:
        fitting = [n for n in range(_MOST) if self.takes(n)]
        if not fitting:
            return "takes other arguments"
        least, most = fitting[0], fitting[-1]
        many = f"{least}" if least == most else f"at least {least}" if most == _MOST - 1 else f"{least} to {most}"
        return f"takes {many} argument{'' if many == '1' else 's'}"

    @cached_property
    def _type_parameters(self) -> list[Any]:
        listed = self.function.child_by_field_name("type_parameters")
        return [n for n in listed.named_children if n.type == "type_parameter"] if listed is not None and self.suffix in TS else []

    @cached_property
    def least_types(self) -> int:
        return sum(n.child_by_field_name("value") is None for n in self._type_parameters)

    def takes_types(self, count: int) -> bool:
        """TypeScript: whether a call can write so many type arguments; it can always write none."""
        return not count or self.least_types <= count <= len(self._type_parameters)

    def types_in_words(self) -> str:
        least, most = self.least_types, len(self._type_parameters)
        many = f"{least}" if least == most else f"{least} to {most}"
        return f"takes {many if most else 'no'} type argument{'' if many == '1' else 's'}"

    @cached_property
    def names(self) -> frozenset[str]:
        return frozenset(one.name.lstrip(".") for one in parameters_of(f"_{self.suffix}", self.function) or [])

    def may_be_left_out(self, index: int, voids: Collection[str]) -> bool:
        """TypeScript: whether the type takes ``void``, as far as the text can say, or is one of *voids*, the names of types that do."""
        kind = self.parameters[index].child_by_field_name("type") if index < len(self.parameters) else None
        own = self.function.child_by_field_name("type_parameters")
        names = {*voids, *(_text(n) for n in _leaves(own))} if own is not None else {*voids}
        return kind is not None and any(_text(n) == "void" or _text(n) in names for n in _of_its_own(kind))

    def widens(self, index: int, old: Declared, types: Types) -> bool:
        """TypeScript: whether the type of a parameter takes all that it took."""
        was, now = (each.parameters[min(index, len(each.parameters) - 1)].child_by_field_name("type") for each in (old, self))
        return self.suffix in TS and was is not None and now is not None and types.widens(was, now)

    def takes_undefined(self, index: int, types: Types, *, is_new: bool) -> bool:
        """TypeScript: whether a parameter takes ``undefined``: it can be left out, or its type says so."""
        one = self.parameters[min(index, len(self.parameters) - 1)]
        kind = one.child_by_field_name("type")
        is_left_out = one.type == "optional_parameter" or one.child_by_field_name("value") is not None
        return is_left_out or kind is None or types.can_be(kind, ("undefined", "any", "unknown"), is_new=is_new)

    def slot(self, index: int) -> tuple[str, tuple[str, ...]]:
        """The name and the type of the parameter that takes an argument: not its default, nor whether it can be left out."""
        listed = parameters_of(f"_{self.suffix}", self.function) or []
        listed = [one for one, node in zip(listed, self._all, strict=False) if not _is_receiver(node)] if self.suffix == ".rs" else listed
        one = listed[min(index, len(listed) - 1)] if listed else None
        return (one.name.lstrip("."), one.type) if one is not None else ("", ())


def declared(path: str, tree: Any | None, name: str, first: int, last: int, function_at: tuple[int, int] | None = None) -> Declared | None:
    node = _declaration(tree.root_node, name, first, last, function_at) if tree is not None else None
    function = next(_functions(node), None) or function_type(node) or node if node is not None else None
    if node is None or function is None:
        return None
    listed = function.child_by_field_name("parameters") or function.child_by_field_name("parameter")
    return Declared(path, node, function) if listed is not None and not listed.has_error else None


def calls_at(tree: Any | None, rows: list[bytes], name: str, line: int, column: int | None) -> list[Given | None]:
    """The calls whose name begins there, or without a column those of the *name* on that line. None: the name is there and nothing calls it.
    ``{ onSave }`` takes it out of an object: nothing at all where the function around it does no more than call it, which has places of its own."""
    if tree is None:
        return [None]
    found = named_at(tree, rows, name, line, column)
    if found and all(leaf.type == "shorthand_property_identifier_pattern" for leaf in found):
        return [None] if any(_is_handed_on(leaf) for leaf in found) else []
    return [_call(leaf) for leaf in found if leaf.is_named] or [None]


def is_no_use(tree: Any | None, rows: list[bytes], line: int, column: int | None) -> bool:
    """Whether the file does no more with the name there than declare it, ``export enum Price {``, or hand it to who imports the file:
    ``export default price``, ``export = price``, ``module.exports = { price }``, ``exports.price = price``. In an object of an object it may be
    more: ``export default { methods: { price } }``."""
    leaf = next(iter(named_at(tree, rows, "", line, column)), None) if tree is not None and column is not None else None
    if leaf is None:
        return False
    inner, around = leaf, leaf.parent
    if around is not None and around.type.endswith(("_declaration", "_signature")) and around.child_by_field_name("name") == leaf:
        return True
    if around is not None and around.type == "pair" and around.child_by_field_name("value") == inner:
        inner, around = around, around.parent
    if around is not None and around.type == "object":
        inner, around = around, around.parent
    if around is None:
        return False
    if around.type == "export_statement":
        return True
    if around.type != "assignment_expression" or around.child_by_field_name("right") != inner:
        return False
    written = _text(around.child_by_field_name("left"))
    return written == "module.exports" or written.rpartition(".")[0] in ("module.exports", "exports")


def named_at(tree: Any, rows: list[bytes], name: str, line: int, column: int | None) -> list[Any]:
    """Where a name begins there, or without a column each place of the *name* on that line."""
    if column is None:
        return [leaf for leaf in _on_line(tree.root_node, line - 1) if _text(leaf) == name]
    leaf = leaf_at(tree, rows, line, column)
    return [leaf] if leaf is not None else []


def leaf_at(tree: Any, rows: list[bytes], line: int, column: int) -> Any | None:
    """The first leaf at an exact source line and character column."""
    if not 1 <= line <= len(rows):
        return None
    at = (line - 1, len(rows[line - 1].decode("utf-8", "replace")[:column].encode()))
    leaf = tree.root_node.descendant_for_point_range(at, at)
    while leaf is not None and leaf.children and leaf.children[0].start_point == leaf.start_point:
        leaf = leaf.children[0]
    return leaf if leaf is not None and leaf.start_point == at else None


def _fitted(old: Declared, call: Given, voids: Collection[str]) -> bool:
    """Whether the call gave what it took before."""
    count = call.count - (1 if old.receiver and call.by_type else 0)
    return old.takes(count) or any(old.may_be_left_out(i, voids) for i in range(count, len(old.parameters)))


def fits(
    old: Declared | None, new: Declared, call: Given, types: Types, *, is_new: bool, runs_anyway: bool, voids: Collection[str] = ()
) -> tuple[str, str]:
    """``fits``, ``refused`` or ``open``, and why. *old*: None where there was nothing of it before. *is_new*: the diff wrote it, so what it gives is meant for what is declared now."""
    if call.is_unread:
        return "open", "its parameters changed, and nobody can count here what this call gives in a macro"
    if call.spreads:
        return "open", "its parameters changed, and what this call spreads is not known"
    if (old is not None and old.is_typed) or new.is_typed:
        return "open", "its parameters changed, and a type says how it is called"
    if new.signatures or (old is not None and old.signatures):
        return _fits_one(old, new, call.count, is_new=is_new)
    count = call.count - (1 if new.receiver and call.by_type else 0)
    if not new.takes(count):
        if old is not None and not is_new and not runs_anyway and not _fitted(old, call, voids):
            return "open", "its parameters changed, and this call, as it reads, did not fit before"
        if any(new.may_be_left_out(i, voids) for i in range(count, len(new.parameters))):
            return "open", "its parameters changed, and what this call leaves out may be nothing"
        said = f"it {new.in_words()} now, and this gives {count}"
        return ("open", f"{said}: JavaScript runs it all the same") if runs_anyway else ("refused", said)
    if old is not None and old.takes_types(call.types) and not new.takes_types(call.types):  # those of ``new Box<Row>()`` are the class's
        return "refused", f"it {new.types_in_words()} now, and this gives {call.types}"
    if old is None or is_new:
        return "fits", ""
    if old.receiver != new.receiver:
        return "open", "how it takes `self` changed"
    for i, ((was, its_type), (now, type_now)) in enumerate((old.slot(i), new.slot(i)) for i in range(count)):
        if not old.has_place(i):  # only JavaScript ran such a call, and the change puts it right everywhere else
            said = f"argument {i + 1} of this call had no parameter before, and {f'goes to `{now}`' if now else 'has one'} now"
            return ("open", said) if runs_anyway else ("fits", "")
        if was and now and was != now and (was in new.names or now in old.names):  # else it only has another name
            return "open", f"what this call gives for `{was}` goes to `{now}` now"
        if its_type != type_now and not new.widens(i, old, types):
            return "open", f"the type of `{now}` changed" if now else f"what it takes in place {i + 1} changed"
        if new.suffix in TS and i not in call.something and old.takes_undefined(i, types, is_new=False):
            if not new.takes_undefined(i, types, is_new=True):
                return "open", f"{f'`{now}`' if now else 'what it takes in place ' + str(i + 1)} takes no `undefined` any more"
    return "fits", ""


def _fits_one(old: Declared | None, new: Declared, count: int, *, is_new: bool) -> tuple[str, str]:
    """The same for a name with several signatures: the types say which one a call means, so it surely fits only where all that it could mean
    are there as before."""
    now = new.signatures or [new]
    if not any(one.takes(count) for one in now):
        return "refused", f"none of its signatures takes {count} argument{'' if count == 1 else 's'} now"
    meant = [one for one in (old.signatures or [old]) if one.takes(count)] if old is not None else []
    there = [one.takes_each for one in now]
    if is_new or (meant and all(one.takes_each in there for one in meant)):
        as_before = [(one.takes_each, one.beside) for one in now]
        if not is_new and any((one.takes_each, one.beside) not in as_before for one in meant):
            return "open", "a signature that this call can mean says something else beside its parameters now"
        return "fits", ""
    return "open", "its parameters changed, and the types say which of its signatures this call means"


def _is_receiver(parameter: Any) -> bool:
    """Rust: ``&self``, and ``self: Rc<Self>``."""
    pattern = parameter.child_by_field_name("pattern")
    return parameter.type == "self_parameter" or (parameter.type == "parameter" and pattern is not None and _text(pattern) == "self")


def _call(leaf: Any) -> Given | None:
    """The call of what the name stands for: ``price(1)``, ``shop.price(1)``, ``price::<u8>(1)``, ``new Cart(1)``."""
    inner, around, by_type = leaf, leaf.parent, False
    if around is not None and around.type == "token_tree":
        return _call_in_macro(leaf)
    while around is not None:
        called = around.child_by_field_name("function") or around.child_by_field_name("constructor")
        if around.type in ("method_invocation", "object_creation_expression"):  # Java names the method, or the type, in the call itself
            called = around.child_by_field_name("name") or around.child_by_field_name("type")
        listed = around.child_by_field_name("arguments")
        if called == inner and (listed is not None or around.type == "new_expression"):
            given = (
                [n for n in listed.named_children if n.type not in COMMENTS]
                if listed is not None and listed.type != "template_string"
                else []
            )
            if listed is not None and (listed.type == "template_string" or listed.has_error):
                return None  # a tagged template, or arguments that the grammar cannot read
            return Given(
                len(given),
                around.start_point[0] + 1,
                around.end_point[0] + 1,
                any(n.type == "spread_element" for n in given),
                False,
                by_type,
                frozenset(i for i, n in enumerate(given) if _is_value(n)),
                len(listed.named_children) if (listed := around.child_by_field_name("type_arguments")) is not None else 0,
            )
        last = around.named_children[-1] if around.named_children else None
        is_name = (
            around.type in ("attribute", "member_expression", "field_expression", "scoped_identifier", "scoped_type_identifier")
            and last == inner
        )
        if not is_name and around.type not in ("generic_function", "parenthesized_expression", "non_null_expression", "generic_type"):
            return None
        by_type = by_type or around.type == "scoped_identifier"
        inner, around = around, around.parent
    return None


def _is_value(node: Any) -> bool:
    if node.type == "binary_expression" and _text(node.child_by_field_name("operator")) in ("??", "||"):
        return _is_value(node.child_by_field_name("right"))
    if node.type in ("unary_expression", "binary_expression"):  # Rust's grammar gives a sign in front no name: it is the first word
        return _text(node.child_by_field_name("operator") or node.children[0]) not in _GIVES_ONE_SIDE
    return node.type in _VALUES | _FUNCTIONS


def _call_in_macro(leaf: Any) -> Given | None:
    """Rust: a macro holds words and brackets, and no call (https://doc.rust-lang.org/reference/macros.html): ``price(3)`` is the name and
    what stands in the brackets behind it."""
    behind = leaf.next_sibling
    if behind is not None and behind.type == "::":
        return Given(0, leaf.start_point[0] + 1, leaf.end_point[0] + 1, False, True, False)
    if behind is None or behind.type != "token_tree" or behind.children[0].type != "(":
        return None
    said = [n for n in behind.children[1:-1] if n.type not in COMMENTS]
    commas = sum(_text(n) == "," for n in said)
    count = commas + (0 if not said or _text(said[-1]) == "," else 1)
    is_unread = commas > 0 and any(_text(n) in ("|", "||", "<", "$") for n in said)  # a closure's own, or those between types
    before = leaf.prev_sibling
    by_type = before is not None and before.type == "::"
    return Given(count, leaf.start_point[0] + 1, behind.end_point[0] + 1, False, is_unread, by_type)


def _is_handed_on(binding: Any) -> bool:
    """Whether the function in which ``{ onSave }`` stands names it anywhere without calling it: the graph has no place for that."""
    around = binding
    while around.parent is not None and around.child_by_field_name("body") is None:
        around = around.parent
    return any(
        leaf.type in ("identifier", "shorthand_property_identifier") and leaf.text == binding.text and _call(leaf) is None
        for leaf in _leaves(around)
    )


def _on_line(root: Any, row: int) -> Iterator[Any]:
    todo = [root]
    while todo:
        node = todo.pop()
        if not node.start_point[0] <= row <= node.end_point[0]:
            continue
        if node.children:
            todo.extend(reversed(node.children))
        elif node.start_point[0] == row:
            yield node


def _of_its_own(kind: Any) -> Iterator[Any]:
    """A type, and those that it may be instead: not what stands in a function or an object."""
    todo = [kind]
    while todo:
        node = todo.pop()
        if node.type in ("type_annotation", "union_type", "parenthesized_type"):
            todo.extend(node.named_children)
        else:
            yield node


def _leaves(node: Any) -> Iterator[Any]:
    todo = [node]
    while todo:
        one = todo.pop()
        todo.extend(one.children)
        if not one.children:
            yield one


def _name(node: Any) -> str:
    named = node.child_by_field_name("name")
    return _text(named) if named is not None else ""


def _text(node: Any) -> str:
    return (node.text or b"").decode("utf-8", "replace")
