"""Python: what an annotation that is another one now says to who calls the function.

Python runs none of them, so one that comes where none was says nothing new of a call, and neither does a type that is the same one in other words
(``Optional[int]`` and ``int | None``, PEP 604) or that only gets its arguments (``dict`` and ``Dict[str, Any]``: without them nothing was said of
what is in it, PEP 484). That does not hold under a decorator that is not Python's own: ``@app.get("/")`` reads the annotations to know what it
gives the function.
"""

from __future__ import annotations

import ast
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from functools import cached_property, partial

from code_intel.review.fields import _canonical, _with_its_module
from code_intel.review.heads import Head
from code_intel.review.signatures import decorator_base
from pipeline.source import parse_python

_TAKES, _GIVES = "parameters", "return type"


@dataclass(frozen=True)
class Annotated:
    """A function of one side as it is written. *names*: what the names of its module stand for (see ``fields._module_names``)."""

    takes: ast.arguments
    returns: ast.expr | None
    decorators: tuple[str, ...]
    names: Mapping[str, str]

    @staticmethod
    def of(parameters: str | None, returns: ast.expr | None, decorators: Iterable[str], names: Mapping[str, str]) -> Annotated | None:
        """None for what is no Python that this one reads."""
        said = parameters or ""
        try:
            tree = parse_python(f"def f{said if said.startswith('(') else f'({said})'}: pass").body[0]
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return None
        assert isinstance(tree, ast.FunctionDef)
        return Annotated(tree.args, returns, tuple(decorators), names)

    @cached_property
    def types(self) -> dict[str, ast.expr | None]:
        """By the name of each parameter what stands behind its colon."""
        a = self.takes
        every = [*a.posonlyargs, *a.args, *a.kwonlyargs, *(one for one in (a.vararg, a.kwarg) if one is not None)]
        return {one.arg: one.annotation for one in every}

    @property
    def asks(self) -> tuple[object, ...]:
        """What a call has to know: the names, the order, the kinds and the defaults of the parameters."""
        a = self.takes
        names = [tuple(one.arg for one in some if one is not None) for some in (a.posonlyargs, a.args, [a.vararg], a.kwonlyargs, [a.kwarg])]
        return *names, *(tuple(one and ast.dump(one) for one in some) for some in (a.defaults, a.kw_defaults))

    @property
    def is_read_by_others(self) -> bool:
        """Whether a decorator stands on it that is not Python's own."""
        return not all(self._whole(decorator_base(d)).partition(".")[0] in {"builtins", *sys.stdlib_module_names} for d in self.decorators)

    def _whole(self, name: str) -> str:
        first, dot, rest = name.partition(".")
        return f"{self.names.get(first, '')}{dot}{rest}"

    def said(self, type_: ast.expr) -> str:
        return _canonical(type_, partial(_with_its_module, names=dict(self.names)))


def in_the_words_of(before: Annotated, after: Annotated, old: Head, new: Head) -> tuple[Head, bool]:
    """*new*, with each annotation that says nothing else to a call as it was in *old*; and whether a parameter that both have has another type."""
    is_read = before.is_read_by_others or after.is_read_by_others

    def is_another(was: ast.expr | None, now: ast.expr | None) -> bool:
        if was is None or now is None:
            return was is not now and (is_read or now is None)
        return ast.dump(was) != ast.dump(now) and (is_read or not _only_says_more(before.said(was), after.said(now)))

    parts = dict(new.parts)
    is_retyped = any(is_another(before.types[name], type_) for name, type_ in after.types.items() if name in before.types)
    if not is_retyped and before.asks == after.asks:
        parts[_TAKES] = old.parts[_TAKES]
    # of a file that this Python cannot read there is no tree, and its words say all the same that something is returned
    is_known = all((one.returns is None) == (_GIVES not in head.parts) for one, head in ((before, old), (after, new)))
    if is_known and not is_another(before.returns, after.returns):
        parts.pop(_GIVES, None)
        parts |= {_GIVES: old.parts[_GIVES]} if _GIVES in old.parts else {}
    return replace(new, parts=parts), is_retyped


def _only_says_more(was: str, now: str) -> bool:
    """Whether *now* is *was* with arguments for generics that had none: ``list[dict]`` that becomes ``list[dict[str, Any]]``."""
    at = i = 0
    while i < len(now):
        if at < len(was) and was[at] == now[i]:
            at, i = at + 1, i + 1
        elif now[i] == "[" and was[at : at + 1] in ("", ",", "]", "|"):
            opened, i = 1, i + 1
            while opened and i < len(now):
                opened, i = opened + {"[": 1, "]": -1}.get(now[i], 0), i + 1
        else:
            return False
    return at == len(was)
