"""Read a workspace declarative macro's matching arm as a Rust expression."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import lru_cache
from itertools import pairwise
from typing import TYPE_CHECKING, TypeAlias

if TYPE_CHECKING:
    from tree_sitter import Node

    from pipeline.languages.engine import Grammar

_GROUP = {"token_tree", "token_tree_pattern"}
_COMMENTS = {"line_comment", "block_comment"}
_EXPRESSIONS = {"expr", "expr_2021"}
_EXPR_FOLLOW = {b",", b";", b"=>"}
_TYPE_FOLLOW = {b",", b"=>", b":", b"=", b">", b">>", b";", b"|", b"as", b"where"}
_PATTERN_FOLLOW = {b"=>", b",", b"=", b"if", b"in"}
_FOLLOWS = {
    "ty": _TYPE_FOLLOW,
    "path": _TYPE_FOLLOW,
    "pat": _PATTERN_FOLLOW,
    "pat_param": _PATTERN_FOLLOW | {b"|"},
}


@dataclass(frozen=True)
class Fragment:
    kind: str
    text: bytes


Capture: TypeAlias = "Fragment | tuple[Capture, ...]"
Bindings: TypeAlias = dict[bytes, Capture]
Tokens: TypeAlias = "tuple[Node, ...]"


def _token_text(node: Node) -> bytes:
    """The parser created these nodes from in-memory source bytes."""
    source = node.text
    assert source is not None
    return source


def _inside(group: Node) -> Tokens:
    return tuple(child for child in group.children[1:-1] if child.type not in _COMMENTS)


def _repeat(node: Node) -> tuple[Tokens, bytes, bytes]:
    children = node.children
    separator = _token_text(node)[children[-2].end_byte - node.start_byte : children[-1].start_byte - node.start_byte].strip()
    return tuple(child for child in children[2:-2] if child.type not in _COMMENTS), separator, _token_text(children[-1])


def _bindings(nodes: Tokens) -> set[bytes]:
    out = set()
    for node in nodes:
        if node.type == "token_binding_pattern":
            out.add(_token_text(node.children[0]))
        elif node.type in _GROUP:
            out.update(_bindings(_inside(node)))
        elif node.type == "token_repetition_pattern":
            out.update(_bindings(_repeat(node)[0]))
    return out


def _written(tokens: Tokens) -> bytes:
    if not tokens:
        return b""
    parts = [_token_text(tokens[0])]
    for previous, token in pairwise(tokens):
        if previous.end_byte != token.start_byte:
            parts.append(b" ")
        parts.append(_token_text(token))
    return b"".join(parts)


class _IncompleteExpansion(Exception):
    """An expansion cannot be evaluated as written."""


class MacroRules:
    """Try the ordered matcher rules against the input token tree, then transcribe its captures."""

    def __init__(self, grammar: Grammar) -> None:
        self.grammar = grammar
        self._fragment = lru_cache(maxsize=1024)(self._accepts)

    def expand(
        self,
        definition: Node,
        arguments: Node,
        opaque: dict[bytes, str],
        identifiers: dict[bytes, bytes],
        replace: Callable[[Fragment], bytes],
        crate: bytes,
    ) -> bytes | None:
        tokens = _inside(arguments)
        for arm in definition.named_children:
            if arm.type != "macro_rule":
                continue
            left, right = arm.child_by_field_name("left"), arm.child_by_field_name("right")
            if left is None or right is None:
                return None
            matches = (captures for end, captures in self._match(_inside(left), tokens, 0, opaque, identifiers) if end == len(tokens))
            found = next(matches, None)
            if found is not None:
                if any(other != found for other in matches):
                    return None
                try:
                    return self._transcribe(_inside(right), found, replace, crate)
                except _IncompleteExpansion:
                    return None
        return None

    def _match(
        self,
        pattern: Tokens,
        tokens: Tokens,
        at: int,
        opaque: dict[bytes, str],
        identifiers: dict[bytes, bytes],
    ) -> Iterator[tuple[int, Bindings]]:
        if not pattern:
            yield at, {}
            return
        first, rest = pattern[0], pattern[1:]
        if first.type == "token_binding_pattern":
            name, kind = _token_text(first.children[0]), _token_text(first.children[-1]).decode()
            heads = ((end, {name: Fragment(kind, _written(tokens[at:end]))}) for end in self._ends(kind, tokens, at, opaque))
        elif first.type == "token_repetition_pattern":
            heads = self._repeated(first, tokens, at, opaque, identifiers)
        elif at == len(tokens):
            return
        elif first.type == "token_tree_pattern":
            other = tokens[at]
            if other.type != "token_tree" or _token_text(other.children[0]) != _token_text(first.children[0]):
                return
            contents = _inside(other)
            heads = (
                (at + 1, bindings)
                for end, bindings in self._match(_inside(first), contents, 0, opaque, identifiers)
                if end == len(contents)
            )
        elif (
            _token_text(first) == identifiers.get(_token_text(tokens[at]), _token_text(tokens[at]))
            and _token_text(tokens[at]) not in opaque
        ):
            heads = iter(((at + 1, {}),))
        else:
            return
        for end, captures in heads:
            for last, following in self._match(rest, tokens, end, opaque, identifiers):
                yield last, captures | following

    def _repeated(
        self,
        repetition: Node,
        tokens: Tokens,
        at: int,
        opaque: dict[bytes, str],
        identifiers: dict[bytes, bytes],
    ) -> Iterator[tuple[int, Bindings]]:
        body, separator, op = _repeat(repetition)
        names = _bindings(body)
        pending: list[tuple[int, tuple[Bindings, ...]]] = [(at, ())]
        while pending:
            end, rows = pending.pop()
            if rows or op != b"+":
                yield end, {name: tuple(row[name] for row in rows) for name in names}
            if rows and op == b"?":
                continue
            start = end
            if rows and separator:
                if end == len(tokens) or _token_text(tokens[end]) != separator:
                    continue
                start += 1
            pending.extend(
                (last, (*rows, captures)) for last, captures in self._match(body, tokens, start, opaque, identifiers) if last > start
            )

    def _ends(self, kind: str, tokens: Tokens, at: int, opaque: dict[bytes, str]) -> Iterator[int]:
        if at < len(tokens):
            token = tokens[at]
            if kind == "tt":
                yield at + 1
                return
            if forwarded := opaque.get(_token_text(token)):
                if kind == forwarded and kind not in _EXPRESSIONS:
                    yield at + 1
                    return
                if kind not in _EXPRESSIONS or forwarded not in _EXPRESSIONS:
                    return
            if kind == "ident":
                if token.type in {"identifier", "type_identifier", "mutable_specifier", "self", "super", "crate"} or (
                    _token_text(token)[:1].isalpha() and not token.named_children and token.type == _token_text(token).decode()
                ):
                    yield at + 1
                return
            if kind == "block":
                if token.type == "token_tree" and _token_text(token.children[0]) == b"{":
                    yield at + 1
                return
            if kind == "stmt" and _token_text(token) == b";":
                yield at + 1
                return
            for end in _fragment_boundaries(kind, tokens, at):
                if self._fragment(kind, _written(tokens[at:end])):
                    yield end
                    return  # Rust parses a fragment once, consuming its complete syntax.
        if kind == "vis":
            yield at

    def _accepts(self, kind: str, source: bytes) -> bool:
        """Use the Rust grammar in the syntactic position specified by the fragment."""
        if kind == "literal":
            return self._literal(source)
        if kind == "lifetime":
            return source.startswith(b"'") and source[1:].decode().isidentifier()
        if kind in ("expr", "expr_2021"):
            return self.expression(source)[0] is not None
        if kind in ("ty", "path"):
            definition = self.grammar.parse(b"type __macro_type = " + source + b";").root_node
            if definition.has_error or len(definition.named_children) != 1:
                return False
            binding = definition.named_children[0].child_by_field_name("type")
            return binding is not None and (
                kind != "path"
                or binding.type
                in {
                    "type_identifier",
                    "scoped_type_identifier",
                    "generic_type",
                }
            )
        if kind in ("pat", "pat_param"):
            code = b"fn __macro_pattern() { let " + source + b" = (); }"
            return not self.grammar.parse(code).root_node.has_error
        if kind == "stmt":
            body = self._body(b"fn __macro_statement() { " + source + b"; }")
            if body is None:
                return False
            statements = [child for child in body.named_children if child.type != "empty_statement"]
            if source == b";":
                return not statements
            if len(statements) != 1:
                return False
            # The separator semicolon is its own statement, except in an item that requires one.
            return not source.endswith(b";") or (
                statements[0].type.endswith(("_item", "_declaration")) and (statements[0].type != "let_declaration")
            )
        if kind == "item":
            root = self.grammar.parse(source).root_node
            return (
                not root.has_error
                and len(root.named_children) == 1
                and root.named_children[0].type.endswith(
                    ("_item", "_declaration", "_definition"),
                )
            )
        if kind in ("meta", "vis"):
            prefix = b"#[" + source + b"] " if kind == "meta" else source + b" "
            root = self.grammar.parse(prefix + b"fn __macro_item() {}").root_node
            return not root.has_error and len(root.named_children) == (2 if kind == "meta" else 1)
        return False

    def _literal(self, text: bytes) -> bool:
        node, _ = self.expression(text.removeprefix(b"-").strip())
        return node is not None and node.type.endswith("_literal")

    def expression(
        self,
        text: bytes,
        identifiers: dict[bytes, bytes] | None = None,
    ) -> tuple[Node | None, bytes]:
        source = b"fn __macro_expr() { let __value = " + text + b"; }"
        body = self._body(source)
        if body is None or len(body.named_children) != 1:
            return None, source
        value = body.named_children[0].child_by_field_name("value")
        if value is not None and identifiers:
            rewritten = _identifier_spelling(source, value, identifiers)
            if rewritten != source:
                body = self._body(rewritten)
                if body is None or len(body.named_children) != 1:
                    return None, rewritten
                return body.named_children[0].child_by_field_name("value"), rewritten
        return value, source

    def _body(self, source: bytes) -> Node | None:
        root = self.grammar.parse(source).root_node
        if root.has_error or len(root.named_children) != 1:
            return None
        return root.named_children[0].child_by_field_name("body")

    def _transcribe(
        self,
        nodes: Tokens,
        captures: Bindings,
        replace: Callable[[Fragment], bytes],
        crate: bytes,
    ) -> bytes:
        out = []
        for node in nodes:
            if node.type == "metavariable":
                if _token_text(node) == b"$crate":
                    out.append(crate)
                elif isinstance(value := captures.get(_token_text(node)), Fragment):
                    out.append(replace(value))
                else:
                    raise _IncompleteExpansion
            elif node.type == "token_tree":
                out.append(
                    _token_text(node.children[0])
                    + self._transcribe(_inside(node), captures, replace, crate)
                    + _token_text(node.children[-1])
                )
            elif node.type == "token_repetition":
                body, separator, _op = _repeat(node)
                values = {name: value for name, value in captures.items() if isinstance(value, tuple) and name in _metavariables(body)}
                if values:
                    if len({len(value) for value in values.values()}) != 1:
                        raise _IncompleteExpansion
                    rows = zip(*values.values(), strict=True)
                    out.append(
                        (b" " + separator + b" ").join(
                            self._transcribe(body, captures | dict(zip(values, row, strict=True)), replace, crate) for row in rows
                        )
                    )
                else:
                    raise _IncompleteExpansion
            elif node.type not in _COMMENTS:
                out.append(_token_text(node))
        return b" ".join(out)


def _fragment_boundaries(kind: str, tokens: Tokens, at: int) -> Iterator[int]:
    """Use Rust's fragment follow sets to avoid reparsing the rest of a repetition."""
    if kind == "literal":
        yield at + (2 if _token_text(tokens[at]) == b"-" and at + 1 < len(tokens) else 1)
        return
    if kind == "lifetime":
        # Tree-sitter token trees can split a single Rust lifetime at the apostrophe.
        splits = _token_text(tokens[at]) == b"'" and at + 1 < len(tokens) and tokens[at].end_byte == tokens[at + 1].start_byte
        yield at + (2 if splits else 1)
        return
    follows = _EXPR_FOLLOW if kind in _EXPRESSIONS or kind == "stmt" else _FOLLOWS.get(kind)
    if follows is None:
        yield from range(len(tokens), at, -1)
        return
    for end in range(at + 1, len(tokens)):
        token = tokens[end]
        text = _token_text(token)
        if text in follows:
            yield end
        elif kind in {"ty", "path"} and token.type == "token_tree" and _token_text(token.children[0]) in {b"{", b"["}:
            yield end
        elif kind == "stmt":
            before = tokens[end - 1]
            if before.type == "token_tree" and _token_text(before.children[0]) == b"{" and text not in {b"else", b".", b"?"}:
                yield end
    yield len(tokens)


def _metavariables(nodes: Tokens) -> set[bytes]:
    out = set()
    for node in nodes:
        if node.type == "metavariable":
            out.add(_token_text(node))
        elif node.type in _GROUP:
            out.update(_metavariables(_inside(node)))
        elif node.type == "token_repetition":
            out.update(_metavariables(_repeat(node)[0]))
    return out


def _identifier_spelling(source: bytes, value: Node, identifiers: dict[bytes, bytes]) -> bytes:
    """Captured locals use synthetic identifiers. Keep their original spelling in other namespaces."""
    edits = []
    stack = [value]
    while stack:
        node = stack.pop()
        if node.type == "token_tree":  # The next macro still has to receive the identifier with its hygiene.
            continue
        name = identifiers.get(_token_text(node))
        if name is None:
            stack.extend(node.named_children)
            continue
        parent = node.parent
        if node.type == "identifier" and parent is not None:
            if parent.type == "shorthand_field_initializer":
                edits.append((node.start_byte, node.end_byte, name + b": " + _token_text(node)))
                continue
            if parent.type not in {"scoped_identifier", "scoped_type_identifier", "macro_invocation"}:
                continue
        edits.append((node.start_byte, node.end_byte, name))
    for start, end, name in sorted(edits, reverse=True):
        source = source[:start] + name + source[end:]
    return source
