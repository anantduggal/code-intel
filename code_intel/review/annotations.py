"""Python: what an annotation that is another one now says to who calls the function.

Python runs none of them, so one that comes where none was says nothing new of a call, and neither does a type that is the same one in other words
(``Optional[int]`` and ``int | None``, PEP 604) or that only gets its arguments (``dict`` and ``Dict[str, Any]``: without them nothing was said of
what is in it, PEP 484). That does not hold under a decorator that is not Python's own: ``@app.get("/")`` reads the annotations to know what it
gives the function.

A type that takes all that it took is told to nobody who gives a value: :func:`_takes`.
"""

from __future__ import annotations

import ast
import builtins
import collections
import collections.abc
import inspect
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cached_property, partial

from code_intel.review.fields import _ANY, _args, _canonical, _union_members, _with_its_module
from code_intel.review.heads import Head
from code_intel.review.signatures import decorator_base
from pipeline.source import parse_python

_TAKES, _GIVES = "parameters", "return type"
#: Modules whose classes Python is asked about here; a class of the project, or of a library, is not known.
_ASKED = {"builtins": builtins, "collections": collections, "collections.abc": collections.abc}
_WRITABLE = (collections.abc.MutableSequence, collections.abc.MutableSet, collections.abc.MutableMapping)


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

    @cached_property
    def named(self) -> Callable[[ast.expr], str]:
        return partial(_with_its_module, names=dict(self.names))

    def said(self, type_: ast.expr) -> str:
        return _canonical(type_, self.named)


@dataclass(frozen=True)
class _Type:
    """A type as it is written, and the side that says what its names mean."""

    node: ast.expr
    side: Annotated

    @cached_property
    def said(self) -> str:
        return self.side.said(self.node)

    @cached_property
    def members(self) -> list[_Type]:
        """Those of a union, or itself; what stands in quotes is read."""
        node = self.node
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                node = parse_python(node.value.strip(), mode="eval").body
            except SyntaxError:
                return [self]
        return [_Type(one, self.side) for one in _union_members(node, self.side.named) or [node]]

    @cached_property
    def python_class(self) -> type | None:
        """The class of Python that it names, by the import of the name."""
        module, _, name = self.side.said(self.node.value if isinstance(self.node, ast.Subscript) else self.node).rpartition(".")
        found = getattr(_ASKED.get(module), name, None)
        return found if isinstance(found, type) else None

    @cached_property
    def parts(self) -> list[_Type]:
        return [_Type(one, self.side) for one in _args(self.node)] if isinstance(self.node, ast.Subscript) else []


def in_the_words_of(before: Annotated, after: Annotated, old: Head, new: Head) -> tuple[Head, frozenset[str]]:
    """*new*, with each annotation that says nothing else to a call as it was in *old*; and the parameters that both have whose type does not take
    all that it took."""
    is_read = before.is_read_by_others or after.is_read_by_others

    def is_another(was: ast.expr | None, now: ast.expr | None) -> bool:
        if was is None or now is None:
            return was is not now and (is_read or now is None)
        return ast.dump(was) != ast.dump(now) and (is_read or not _only_says_more(before.said(was), after.said(now)))

    parts = dict(new.parts)
    others = {name: type_ for name, type_ in after.types.items() if name in before.types and is_another(before.types[name], type_)}
    if not others and before.asks == after.asks:
        parts[_TAKES] = old.parts[_TAKES]
    # of a file that this Python cannot read there is no tree, and its words say all the same that something is returned
    is_known = all((one.returns is None) == (_GIVES not in head.parts) for one, head in ((before, old), (after, new)))
    if is_known and not is_another(before.returns, after.returns):
        parts.pop(_GIVES, None)
        parts |= {_GIVES: old.parts[_GIVES]} if _GIVES in old.parts else {}
    return replace(new, parts=parts), frozenset(
        name for name, now in others.items() if is_read or (was := before.types[name]) is None or not _takes(now, was, before, after)
    )


def _takes(now: ast.expr | None, was: ast.expr, before: Annotated, after: Annotated) -> bool:
    """Whether a parameter still takes every value that it took. Without an annotation it takes all (PEP 484)."""
    return now is None or _is_a(_Type(was, before), _Type(now, after))


def _is_a(one: _Type, other: _Type) -> bool:
    """Whether each value of the type *one* is of the type *other*, as far as the two texts and Python's own classes prove it. What is not sure is
    not so: a class of the project, a type variable, ``int`` for ``float``."""
    if len(one.members) > 1 or len(other.members) > 1:
        return all(any(_is_a(a, b) for b in other.members) for a in one.members)
    a, b = one.members[0], other.members[0]
    if a.said == b.said or b.said in (_ANY, "builtins.object"):
        return True
    if a.python_class is None or b.python_class is None or not _is_below(a.python_class, b.python_class):
        return False
    said = [p.said for p in b.parts]
    if said in ([_ANY] * len(said), [p.said for p in a.parts]):
        return True  # ``list`` and ``list[Any]`` say nothing of what is in it
    if b.python_class is collections.abc.Callable:
        return _is_called_as(a.parts, b.parts)
    in_a, in_b = ([p for p in each.parts if not _is_dots(p)] for each in (a, b))
    if issubclass(b.python_class, _WRITABLE) or not a.parts:
        return False  # who has the list can put into it what the other one does not take (PEP 484, invariance)
    if b.python_class is tuple:
        in_b *= len(in_a) if len(in_b) < len(b.parts) else 1
        return len(in_a) == len(in_b) and len(a.parts) - len(in_a) <= len(b.parts) - len(in_b) and all(map(_is_a, in_a, in_b))
    if a.python_class is tuple and len(in_b) == 1:
        return all(_is_a(each, in_b[0]) for each in in_a)
    if b.python_class is collections.abc.Mapping and len(in_a) == len(in_b) == 2:
        return in_a[0].said == in_b[0].said and _is_a(in_a[1], in_b[1])
    return len(in_a) == len(in_b) == 1 and _is_a(in_a[0], in_b[0])


def _is_below(one: type, other: type) -> bool:
    """An abstract class stands for others, which can lack what it has itself: an ``Iterable`` can be a list, and that is not ``Hashable``."""
    return other in one.__mro__ if inspect.isabstract(one) else issubclass(one, other)


def _is_called_as(one: Sequence[_Type], other: Sequence[_Type]) -> bool:
    """``Callable[[A], B]``: it has to take what the other one is given, and to give what the other one gives."""
    if len(one) != 2 or len(other) != 2 or not _is_a(one[1], other[1]):
        return False
    if _is_dots(one[0]) or _is_dots(other[0]):
        return True
    lists = [each[0].node.elts if isinstance(each[0].node, ast.List) else None for each in (one, other)]
    if lists[0] is None or lists[1] is None or len(lists[0]) != len(lists[1]):
        return False
    return all(_is_a(_Type(b, other[0].side), _Type(a, one[0].side)) for a, b in zip(*lists, strict=True))


def _is_dots(one: _Type) -> bool:
    return isinstance(one.node, ast.Constant) and one.node.value is ...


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
