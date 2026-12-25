"""Names in a macro call's tokens that are no Rust as they stand (`select! { v = rx.recv() => take(v) }`): which of them are bound there.

The grammar gives such a call as a bag of words. A name that its tokens bind is a variable from there on, and no function of that name:
by `let`, by `for .. in`, by the parameters of a closure and of a function that is written there, by what stands in front of the `=` or the `=>` of
an arm, and by a `const` or a `static` for its whole block.
"""

from __future__ import annotations

import re
from collections import Counter
from itertools import pairwise
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tree_sitter import Node as SyntaxNode

A_NAME = frozenset({"identifier", "primitive_type"})  # a function can be called `char`
_IN_A_PATTERN = {"identifier": "n", "::": ":", "token_tree": "t", "mutable_specifier": "m", "ref": "m", "&": "m"}
_A_PATTERN = re.compile(r"m*(?:n(?::n)*t?|t)")  # `mut v`, `Some(v)`, `io::Kind { v }`, `(a, b)`
_BEFORE_A_CLOSURE = frozenset({",", "=", "=>", "move", "return", ";", "&"})


def unbound_names(tree: SyntaxNode, bound: Counter[str] | None = None, *, sure: bool = False) -> Iterator[int]:
    """The first byte of each name in a token tree that nothing in the macro call binds. ``bound``: how often what stands around it binds
    a name; it is the same again behind the tree. ``sure``: also those that may be bound, by `v => ..`, which can be a key."""
    bound = Counter() if bound is None else bound
    tokens = tree.children
    here, arm = _constants(tokens), frozenset[str]()  # what holds to the end of the tree, and to the end of an arm or an argument
    behind, inside = list[str](), frozenset[str]()  # of a `let`: from its `;` on; of an `if let`, a `for`: in the next `{ .. }`
    bound.update(here)
    # of `v = go(v) => ..`: `v`, and where the `=` and the `=>` stand; between the two it is none yet
    own, asks = frozenset[str](), list[int]()
    i, begins = 1, True
    while i < len(tokens):
        kind = tokens[i].type
        if begins:
            bound.subtract(arm)
            begins, arm = False, _of_an_arm(tokens, i, sure=sure)
            own = arm
            bound.update(arm)
            equals = _next(tokens, i, ("=", "=>", ",", ";")) if own else 0
            asks = [equals, _next(tokens, i, ("=>",))] if own and tokens[equals].type == "=" else []
        if len(asks) == 2 and i >= asks[0]:
            bound.subtract(own)
            arm, asks = arm - own, asks[1:]
        if len(asks) == 1 and i >= asks[0]:
            bound.update(own - arm)
            arm, asks = arm | own, []
        if kind in ("let", "for"):
            end = _next(tokens, i, ("=", ":", ";") if kind == "let" else ("in", ";"))
            names = _bound_by(tokens[i + 1 : end])
            if kind == "for" or tokens[i - 1].type in ("if", "while", "&&"):
                inside |= names
            else:
                behind += names
            i = end
        elif kind == "fn" and (given := _next(tokens, i, ("token_tree",))) < len(tokens):  # `fn go(n: u8, k in 0..9) { .. }`
            names = _parameters(tokens[given])
            bound.update(names)
            yield from unbound_names(tokens[given], bound, sure=sure)
            bound.subtract(names)
            inside |= names
            i = given
        elif kind == "|" and (i == 1 or tokens[i - 1].type in _BEFORE_A_CLOSURE):
            end = _next(tokens, i, ("|",))
            names = _bound_by(tokens[i + 1 : end]) - arm
            bound.update(names)
            arm |= names
            i = end
        elif kind == "token_tree":
            braces = (tokens[i].text or b"").startswith(b"{")
            within = inside if braces else ()
            bound.update(within)
            yield from unbound_names(tokens[i], bound, sure=sure)
            bound.subtract(within)
            if braces:
                inside, begins = frozenset(), tokens[i - 1].type == "=>"
        elif kind == ";":
            bound.update(behind)
            here += behind
            behind, begins = [], True
        elif kind == ",":
            begins = True
        elif kind in A_NAME and not bound[_text(tokens[i])]:
            yield tokens[i].start_byte
        i += 1
    bound.subtract(here)
    bound.subtract(arm)


def _constants(tokens: list[SyntaxNode]) -> list[str]:
    """The constants that a block declares, `const MAX: u8 = 1`, `static mut ON: bool = false`: in force before their line, too. The one of
    `<const N: usize>` is a parameter."""
    found, angles = [], 0
    for i, token in enumerate(tokens[1:-3], 1):
        angles = max(0, angles + {"<": 1, ">": -1, ">>": -2}.get(token.type, 0)) if token.type != ";" else 0
        if token.type in ("const", "static") and not angles:
            name = i + 2 if tokens[i + 1].type == "mutable_specifier" else i + 1
            if tokens[name].type == "identifier" and tokens[name + 1].type == ":":
                found.append(_text(tokens[name]))
    return found


def _parameters(given: SyntaxNode) -> frozenset[str]:
    """The names of a function's parameters, also those of `proptest!`, `n in 0..9`."""
    return frozenset(_text(name) for name, behind in pairwise(given.children) if name.type in A_NAME and _text(behind) in (":", "in"))


def _of_an_arm(tokens: list[SyntaxNode], first: int, *, sure: bool) -> frozenset[str]:
    """What an arm binds that begins at ``first``: `v = rx.recv() => ..`, `Some(v) => ..`. A bare `v => ..` can be a key, too: it is bound
    where what follows takes it up."""
    arrow = _next(tokens, first, ("=>", ",", ";"))
    if arrow + 1 >= len(tokens) or tokens[arrow].type != "=>":
        return frozenset()
    if sure:  # in front of a `=>` alone can stand an expression, too: `hashmap! { go(1) => 2 }`
        pattern = tokens[first : _next(tokens, first, ("=", "=>"))]
        is_one = first + len(pattern) < arrow and _A_PATTERN.fullmatch("".join(_IN_A_PATTERN.get(token.type, "?") for token in pattern))
        return _bound_by(pattern) if is_one else frozenset()
    if tokens[first + 1].type != "=>":
        return _names(tokens[first : min(arrow, _next(tokens, first, ("=", "=>")))])
    takes_up = arrow + 2 if tokens[arrow + 1].type == "token_tree" else _next(tokens, arrow, (",",))
    return _names(tokens[first:arrow]) & _names(tokens[arrow + 1 : takes_up])


def _next(tokens: list[SyntaxNode], after: int, kinds: tuple[str, ...]) -> int:
    """The place of the next token of one of these kinds. `in` is a name to the grammar."""
    at = (k for k in range(after + 1, len(tokens)) if tokens[k].type in kinds or (tokens[k].text == b"in" and "in" in kinds))
    return next(at, len(tokens))


def _bound_by(pattern: list[SyntaxNode], *, in_braces: bool = False) -> frozenset[str]:
    """The names that a pattern binds, `(mut a, Some(b))`, `Twig { leaf, bud: b }`, `x: Kind`: no constructor, no field and no type."""
    found, is_type, before = set[str](), False, ""
    for token, behind in zip(pattern, [*pattern[1:], None], strict=True):
        after = behind.type if behind is not None else ""
        if token.type in (",", ":"):
            is_type = token.type == ":" and not in_braces
        elif is_type:
            continue
        elif token.type == "token_tree":
            found |= _bound_by(token.children, in_braces=_text(token).startswith("{"))
        elif token.type in A_NAME and before != "::" and after not in ("::", "token_tree") and not (in_braces and after == ":"):
            found.add(_text(token))
        before = token.type
    return frozenset(found)


def _names(tokens: list[SyntaxNode]) -> frozenset[str]:
    """The names in these tokens and in the trees among them."""
    found, todo = set(), [*tokens]
    while todo:
        token = todo.pop()
        todo += token.children
        if token.type in A_NAME:
            found.add(_text(token))
    return frozenset(found)


def _text(token: SyntaxNode) -> str:
    return (token.text or b"").decode("utf-8", "replace")
