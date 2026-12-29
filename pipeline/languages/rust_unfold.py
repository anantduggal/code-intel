"""Items that stand between the brackets of a macro call: ``cfg_fs! { pub mod fs; }``, ``pin_project! { pub struct Take<T> { .. } }``.

The grammar gives such a call as a bag of words. Where the words are items and nothing else, the call around them is taken out of the text before
the file is read, each byte of it a blank: so they stand there like any other item, at their own line and column. Where a call reads as
``if #[cfg(X)] { items } else { items }`` (the form of ``cfg_if!``), each pair of braces is taken so, and its items are built under that `cfg`. No
macro is known by its name. A call in the body of a function is left as it is: there the words can be anything.

What a macro does with its items only its definition says. Where the project has it and it writes them nowhere, the call stays closed; the `cfg`
that it writes in front of each is noted. Of a function in such a call nobody can say that it is dead: `RustFile.macro_at` names the macro.
"""

from __future__ import annotations

import os
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from tree_sitter import Node, Tree

_ITEMS = frozenset(
    {
        *("function_item", "function_signature_item", "struct_item", "union_item", "enum_item", "trait_item", "impl_item", "mod_item"),
        *("const_item", "static_item", "type_item", "associated_type", "use_declaration", "extern_crate_declaration", "foreign_mod_item"),
        "macro_definition",
    }
)
_ASIDE = frozenset({"attribute_item", "inner_attribute_item", "line_comment", "block_comment", "empty_statement"})
_HOLD_ITEMS = frozenset({"mod_item", "impl_item", "trait_item", "foreign_mod_item"})
_CFG = re.compile(r"cfg\s*\((.*)\)\s*", re.DOTALL)

Parse = Callable[[bytes], "Tree"]


class Blank(NamedTuple):
    """A piece of the text that is taken out. In the place of a closing bracket a ``;`` can stand, for an item that the macro lets be without."""

    start: int
    end: int
    first: bytes = b" "


class InCall(NamedTuple):
    """The items of one call, or of one branch in it."""

    start: int
    end: int
    at: int  # where the call begins, with the name of the macro
    macro: str
    gates: tuple[str, ...]  # ``cfg(unix)``: under which they are built


class _Definition(NamedTuple):
    drops: bool  # none of its rules writes what it gets
    gates: tuple[str, ...]


class _Group(NamedTuple):
    node: Node
    gates: tuple[str, ...]
    closing: bytes  # what is written in the place of its closing bracket


def without(source: bytes, blanks: Iterable[Blank]) -> bytes:
    """The text without these pieces, as long as before and with the same lines."""
    out = bytearray(source)
    for start, end, first in blanks:
        out[start:end] = first + re.sub(rb"[^\r\n]", b" ", source[start + 1 : end])
    return bytes(out)


class Unfolder:
    def __init__(self, parse: Parse, definitions: Mapping[str, Iterable[tuple]]) -> None:
        """``definitions``: by file, what `definitions_in` gives."""
        self.parse = parse
        self.own: dict[str, list[tuple[str, _Definition]]] = defaultdict(list)  # the macros of the project, by name, with the file of each
        self._path = ""
        for path, each in definitions.items():
            for name, drops, gates in each:
                self.own[name].append((path, _Definition(drops, gates)))

    def unfold(self, path: str, source: bytes, tree: Tree) -> tuple[bytes, Tree, list[Blank], list[InCall]]:
        """The text and tree of a file with the items of its macro calls in sight, what was taken out, and which items a macro gets."""
        self._path = path
        blanks: list[Blank] = []
        calls: list[InCall] = []
        while b"!" in source:
            taken: list[Blank] = []
            inside: list[InCall] = []
            for statement, call in (found for container in _containers(tree.root_node) for found in _calls(container)):
                at, closing = statement.start_byte, b" "
                groups = self._groups(call)
                for group in groups:
                    first, last = group.node.start_byte + 1, group.node.end_byte - 1
                    taken.append(Blank(at, first, closing))
                    at, closing = last, group.closing
                    inside.append(InCall(first, last, call.start_byte, _macro_name(call), (*_gates_before(statement), *group.gates)))
                if groups:
                    taken.append(Blank(at, statement.end_byte, closing))
            if not taken:
                break
            opened = without(source, taken)
            seen = self.parse(opened)
            if seen.root_node.has_error and not tree.root_node.has_error:
                break
            source, tree = opened, seen
            blanks += taken
            calls += inside
        return source, tree, blanks, calls

    def _groups(self, call: Node) -> list[_Group]:
        """The brackets of a call that hold items and nothing else: its own, or those of each branch of ``if #[cfg(X)] { } else { }``."""
        words = next((c for c in call.named_children if c.type == "token_tree"), None)
        own = self._definitions(_macro_name(call).rpartition("::")[2])
        if words is None or (own and all(d.drops for d in own)):
            return []
        gates = own[0].gates if len(own) == 1 else ()
        if (last := self._holds_items(words)) is not None:
            return [_Group(words, gates, last)] if last else []
        branches = [(branch, under, self._holds_items(branch)) for branch, under in _branches(words)]
        if not any(last for *_, last in branches) or any(last is None for *_, last in branches):
            return []
        return [_Group(branch, (*gates, *under), last or b" ") for branch, under, last in branches]

    def _definitions(self, name: str) -> list[_Definition]:
        """Two crates can have a macro of one name: those that stand nearest to the file."""
        own = [(len(os.path.commonprefix([self._path.split("/"), path.split("/")])), found) for path, found in self.own.get(name, ())]
        return [found for near, found in own if near == max(n for n, _ in own)]

    def _holds_items(self, words: Node) -> bytes | None:
        """None where something else than items stands between the brackets; nothing where there is none; else what ends them."""
        inside = (words.text or b"")[1:-1]
        for last in (b" ", b";"):  # ``thread_local! { static A: u8 = 1 }`` lets the last one be without it
            root = self.parse(inside + last).root_node
            if root.has_error:
                continue
            holds = False
            for child in root.named_children:
                if child.type in _ITEMS:
                    holds = True
                elif (call := _call(child)) is not None:
                    holds = holds or bool(self._groups(call))
                elif child.type not in _ASIDE:
                    return None
            return last if holds else b""
        return None


def definitions_in(root: Node) -> list[tuple[str, bool, tuple[str, ...]]]:
    """Of each macro that a file writes outside of functions: its name, and what it does with the items that it gets (`_Definition`)."""
    written = [each for container in _containers(root) for each in container.named_children if each.type == "macro_definition"]
    return [(_text(macro.child_by_field_name("name")), does.drops, does.gates) for macro in written for does in (_definition(macro),)]


def _containers(root: Node) -> Iterator[Node]:
    """Where items stand: the file, and the body of each module, impl, trait and ``extern`` block."""
    todo = [root]
    while todo:
        container = todo.pop()
        yield container
        bodies = (c.child_by_field_name("body") for c in container.named_children if c.type in _HOLD_ITEMS)
        todo += [body for body in bodies if body is not None]


def _calls(container: Node) -> Iterator[tuple[Node, Node]]:
    for child in container.named_children:
        if (call := _call(child)) is not None:
            yield child, call


def _call(statement: Node) -> Node | None:
    """The macro call that stands there as an item, with a ``;`` behind it or without."""
    inner = statement.named_children[0] if statement.type == "expression_statement" and statement.named_child_count == 1 else statement
    return inner if inner.type == "macro_invocation" else None


def _macro_name(call: Node) -> str:
    return _text(call.child_by_field_name("macro"))


def _gates_before(statement: Node) -> tuple[str, ...]:
    """``#[cfg(test)]`` in front of a call is said of all that the call makes."""
    found: list[str] = []
    before = statement.prev_named_sibling
    while before is not None and before.type in _ASIDE:
        if before.type == "attribute_item" and _CFG.fullmatch(gate := _text(before)[2:-1].strip()):
            found.append(gate)
        before = before.prev_named_sibling
    return tuple(reversed(found))


def _branches(words: Node) -> list[tuple[Node, tuple[str, ...]]]:
    """Each pair of braces in ``if #[cfg(X)] { .. } else if #[cfg(Y)] { .. } else { .. }`` and nothing else, with the `cfg` it is built under."""
    found: list[tuple[Node, tuple[str, ...]]] = []
    before: tuple[str, ...] = ()  # not what the branches above say
    parts = [c for c in words.children[1:-1] if c.type not in _ASIDE]
    at = 0
    while at < len(parts):
        if found:
            if _text(parts[at]) != "else" or not before:
                return []
            at += 1
        condition = None
        if at + 2 < len(parts) and _text(parts[at]) == "if" and parts[at + 1].type == "#":
            condition = _CFG.fullmatch(_text(parts[at + 2])[1:-1].strip())
            at += 3
        if at >= len(parts) or not _text(parts[at]).startswith("{") or (condition is None and not found):
            return []
        found.append((parts[at], (*before, f"cfg({condition[1]})") if condition is not None else before))
        before = (*before, f"cfg(not({condition[1]}))") if condition is not None else ()
        at += 1
    return found


def _definition(macro: Node) -> _Definition:
    """What ``macro_rules!`` says of the items that a call gives it."""
    rules = [rule for rule in macro.named_children if rule.type == "macro_rule"]
    writes, gates = False, list[tuple[str, ...]]()
    for rule in rules:
        left, right = rule.child_by_field_name("left"), rule.child_by_field_name("right")
        bound = {_text(n) for n in _all(left) if n.type == "metavariable"}
        for node in _all(right):
            if node.type == "metavariable" and _text(node) in bound:
                writes = True
                gates.append(_gates_written_before(node))
    return _Definition(not writes, gates[0] if len(rules) == 1 and len(set(gates)) == 1 else ())


def _gates_written_before(variable: Node) -> tuple[str, ...]:
    """``#[cfg(feature = "fs")]`` in ``$( #[cfg(feature = "fs")] #[doc(..)] $item )*``."""
    found: list[str] = []
    before = variable.prev_sibling
    while before is not None and before.type == "token_tree" and before.prev_sibling is not None and before.prev_sibling.type == "#":
        if _CFG.fullmatch(gate := _text(before)[1:-1].strip()) and "$" not in gate:  # ``cfg($when)``: only the call says which
            found.append(gate)
        before = before.prev_sibling.prev_sibling
    return tuple(reversed(found))


def _all(node: Node | None) -> Iterator[Node]:
    todo = [node] if node is not None else []
    while todo:
        one = todo.pop()
        yield one
        todo += reversed(one.children)


def _text(node: Node | None) -> str:
    return (node.text or b"").decode("utf-8", errors="replace") if node is not None else ""
