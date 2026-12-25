"""Names in a macro call's tokens that are no Rust as they stand (`select! { v = rx.recv() => take(v) }`): which of them are bound there.

The grammar gives such a call as a bag of words. A name that its tokens bind is a variable from there on, and no function of that name:
by `let`, by `for .. in`, by a closure's parameters, and by what stands in front of the `=` or the `=>` of an arm.
"""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tree_sitter import Node as SyntaxNode

_BEFORE_A_CLOSURE = frozenset({",", "=", "=>", "move", "return", ";", "&"})


def unbound_names(tree: SyntaxNode, bound: Counter[str] | None = None) -> Iterator[int]:
    """The first byte of each name in a token tree that nothing in the macro call binds. ``bound``: how often what stands around it binds
    a name; it is the same again behind the tree."""
    bound = Counter() if bound is None else bound
    tokens = tree.children
    here, arm = list[str](), frozenset[str]()  # what holds to the end of the tree, and to the end of an arm or an argument
    behind, inside = list[str](), frozenset[str]()  # of a `let`: from its `;` on; of an `if let`, a `for`: in the next `{ .. }`
    i, begins = 1, True
    while i < len(tokens):
        kind = tokens[i].type
        if begins:
            bound.subtract(arm)
            begins, arm = False, _of_an_arm(tokens, i)
            bound.update(arm)
        if kind in ("let", "for"):
            end = _next(tokens, i, ("=", ":", ";") if kind == "let" else ("in", ";"))
            names = _names(tokens[i + 1 : end])
            if kind == "for" or tokens[i - 1].type in ("if", "while", "&&"):
                inside |= names
            else:
                behind += names
            i = end
        elif kind == "|" and (i == 1 or tokens[i - 1].type in _BEFORE_A_CLOSURE):
            end = _next(tokens, i, ("|",))
            names = _names(tokens[i + 1 : end]) - arm
            bound.update(names)
            arm |= names
            i = end
        elif kind == "token_tree":
            braces = (tokens[i].text or b"").startswith(b"{")
            within = inside if braces else ()
            bound.update(within)
            yield from unbound_names(tokens[i], bound)
            bound.subtract(within)
            if braces:
                inside, begins = frozenset(), tokens[i - 1].type == "=>"
        elif kind == ";":
            bound.update(behind)
            here += behind
            behind = []
        elif kind == ",":
            begins = True
        elif kind == "identifier" and not bound[_text(tokens[i])]:
            yield tokens[i].start_byte
        i += 1
    bound.subtract(here)
    bound.subtract(arm)


def _of_an_arm(tokens: list[SyntaxNode], first: int) -> frozenset[str]:
    """What an arm binds that begins at ``first``: `v = rx.recv() => ..`, `Some(v) => ..`. A bare `v => ..` can be a key, too: it is bound
    where what follows takes it up."""
    arrow = _next(tokens, first, ("=>", ","))
    if arrow + 1 >= len(tokens) or tokens[arrow].type == ",":
        return frozenset()
    if tokens[first + 1].type != "=>":
        return _names(tokens[first : min(arrow, _next(tokens, first, ("=", "=>")))])
    takes_up = arrow + 2 if tokens[arrow + 1].type == "token_tree" else _next(tokens, arrow, (",",))
    return _names(tokens[first:arrow]) & _names(tokens[arrow + 1 : takes_up])


def _next(tokens: list[SyntaxNode], after: int, kinds: tuple[str, ...]) -> int:
    """The place of the next token of one of these kinds. `in` is a name to the grammar."""
    at = (k for k in range(after + 1, len(tokens)) if tokens[k].type in kinds or (tokens[k].text == b"in" and "in" in kinds))
    return next(at, len(tokens))


def _names(tokens: list[SyntaxNode]) -> frozenset[str]:
    """The names in these tokens and in the trees among them."""
    found, todo = set(), [*tokens]
    while todo:
        token = todo.pop()
        todo += token.children
        if token.type == "identifier":
            found.add(_text(token))
    return frozenset(found)


def _text(token: SyntaxNode) -> str:
    return (token.text or b"").decode("utf-8", "replace")
