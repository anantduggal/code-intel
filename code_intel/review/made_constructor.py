"""Whether the constructor that Python makes from a class's annotated fields refuses a call that it took before.

Python itself answers. A class and those above it are built once more for each side of the diff as an empty copy: the same
names, bases and options, with no value and no code of the repository in it. What ``dataclasses.dataclass`` and
``typing.NamedTuple`` make of the copy is the constructor. Each call that builds one is then tried on the old constructor
and on the new one, by the arguments it is written with. Where the text does not say what a part is (a library's decorator,
base or metaclass, a value that some function gives, a star argument), nothing is said: that is no sure break.
"""

from __future__ import annotations

import abc
import ast
import builtins
import inspect
import sys
import types
import typing
from dataclasses import KW_ONLY, InitVar, dataclass, field
from pathlib import Path
from typing import ClassVar

from code_intel.review.linemap import Diff
from code_intel.review.listed import DEFS
from code_intel.review.py_names import Module, Place, own_nodes
from code_intel.review.removed_uses import _ADDS_NO_PLAIN_NAME, _ASKED, Queryable, _Head, _parsed, _Stored
from pipeline.source import parse_python

_HINTS: dict[str | None, object] = {
    "dataclasses.KW_ONLY": KW_ONLY,
    "dataclasses.InitVar": InitVar[int],
    "typing.ClassVar": ClassVar[int],
}
TAKES_NOTHING = "(self)"
REFUSED = "what it gives to build one is refused now"
_UNHASHABLE = (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)


class _Unread(Exception):
    """The text does not say what a part of the class is."""


@dataclass
class Constructors:
    """For each class with a changed field: that class and those below it whose constructor or class statement it changed,
    each as an empty copy of the old side and of the new one, or the error with which Python refuses the new one."""

    head: _Head
    changed: dict[str, dict[str, tuple[type, type | Exception]]]

    def undefined(self, seed: str) -> set[str]:
        """The classes that Python no longer lets be defined."""
        return {cid for cid, (_, now) in self.changed[seed].items() if isinstance(now, Exception)}

    def breaks(self, seed: str, cid: str, path: str, line: int | None) -> str:
        """Why a call of *cid* in the definition that starts at *line* of the file (None: outside of all) does not build what it built
        before: it fails now, or gives a value to another field. "" where none does, or where the text does not settle it."""
        was, now = self.changed[seed][cid]
        if isinstance(now, Exception):
            return REFUSED
        module = self.head.module(path)
        if module is None:
            return ""
        why = ""
        for call, at in module.calls():
            if (line in at.owners) if line is not None else not at.owners:
                thing = self.head.type_of(module, call.func, at)
                if thing is not None and thing.what == "class" and thing.id == cid and (said := _breaks(call, was, now)):
                    if said == REFUSED:
                        return said
                    # one that the diff wrote was written for the fields as they are now
                    why = why or ("" if self._is_new(path, call) else said)
        return why

    def _is_new(self, path: str, call: ast.Call) -> bool:
        """Whether the diff wrote any of the lines on which a call stands, or took one out from between them."""
        file, first, last = self.head.diff.by_new().get(path), call.lineno, call.end_lineno or call.lineno
        return file is not None and any(
            first < h.new_start + h.new_len and h.new_start <= last if h.new_len else first <= h.new_start < last for h in file.hunks
        )


def changed_constructors(adapter: Queryable, repo: Path, diff: Diff, classes: list[str], head: _Head | None = None) -> Constructors:
    """What became of the constructors that Python makes from the fields of *classes* (ids on the new side, in Python)."""
    head = head or _Head(_Stored(adapter, repo, diff), diff, set())
    before, after = _Side(head, old=True), _Side(head, old=False)
    out: dict[str, dict[str, tuple[type, type | Exception]]] = {}
    for cid in classes:
        for each in (cid, *head._below(cid)):
            was, now = before.copy_of(each), after.copy_of(each)
            if isinstance(was, type) and now is not None and (isinstance(now, Exception) or _signatures(was) != _signatures(now)):
                out.setdefault(cid, {})[each] = (was, now)
    return Constructors(head, out)


def given_to_post_init(adapter: Queryable, repo: Path, diff: Diff, cid: str, head: _Head | None = None) -> set[int | None]:
    """How many values ``__post_init__`` gets from the ``__init__`` that ``dataclass`` makes for *cid*, and for each class below: the ``InitVar``
    fields, in their order (https://docs.python.org/3/library/dataclasses.html#init-only-variables). None where the text does not settle it."""
    head = head or _Head(_Stored(adapter, repo, diff), diff, set())
    side = _Side(head, old=False)
    fields = [getattr(side.copy_of(each), "__dataclass_fields__", None) for each in (cid, *head._below(cid))]
    return {None if of is None else sum(isinstance(field.type, InitVar) for field in of.values()) for of in fields}


def made_for(adapter: Queryable, repo: Path, diff: Diff, cid: str, head: _Head | None = None) -> tuple[str | None, str | None]:
    """What a constructor takes that no class of the repository writes for *cid*, before the diff and now, as the text of its parameters: the one
    that ``dataclass`` or ``NamedTuple`` makes of the fields, or that of a standard class above it; TAKES_NOTHING where there is none at all. None where
    one is written, or where the text does not settle it."""
    head = head or _Head(_Stored(adapter, repo, diff), diff, set())
    was, now = (_taken_by(_Side(head, old=old).copy_of(cid)) for old in (True, False))
    return was, now


def brings_nothing(adapter: Queryable, repo: Path, diff: Diff, cid: str, base: str, head: _Head | None = None) -> bool:
    """Whether a base that *cid* had under this name says only what sort of class it is: ``abc.ABC``, ``typing.Generic[T]``, ``typing.Protocol``."""
    head = head or _Head(_Stored(adapter, repo, diff), diff, set())
    said = _Side(head, old=True)._statement(cid) if cid.endswith(":Class") else None
    if said is None:
        return False
    module, node = said
    for written in node.bases:
        name = module.origin(written.value if isinstance(written, ast.Subscript) else written, module.place[id(node)]) or ""
        where, _, last = name.rpartition(".")
        if where in ("abc", "typing") and ast.unparse(written).partition("[")[0].rpartition(".")[2] == base:
            found = getattr(_ASKED[where], last, None)
            return isinstance(found, type) and all(each.startswith("_") for each in dir(found))
    return base == "object"


def _taken_by(made: type | Exception | None) -> str | None:
    if not isinstance(made, type) or made.__init__ is _own or made.__new__ is _own:
        return None
    if (way := next((each for each in _signatures(made) if each is not None), None)) is not None:
        said, is_named = [], False
        for p in way.parameters.values():
            if p.kind is p.KEYWORD_ONLY and not is_named:
                said.append("*")
                is_named = True
            said.append(p.name if p.default is p.empty else f"{p.name}=...")
        return f"({', '.join(said)})"
    if made.__init__ is object.__init__ and made.__new__ is object.__new__:
        return TAKES_NOTHING
    if issubclass(
        made, BaseException
    ):  # building one does nothing else, so Python is asked which names it takes: ``ImportError(path=...)``
        return f"({', '.join(['self', '*args', *(f'{name}=...' for name in dir(made) if name[0] != '_' and _takes(made, name))])})"
    return None


def _takes(made: type, name: str) -> bool:
    try:
        made(**{name: None})
    except TypeError:
        return False
    return True


def _signatures(made: type) -> list[inspect.Signature | None]:
    """What building an object of the class takes; None for a way that is not made from fields."""
    ways = [getattr(made, how) for how in ("__init__", "__new__")]
    return [inspect.signature(way) if isinstance(way, types.FunctionType) and way is not _own else None for way in ways]


def _breaks(call: ast.Call, was: type, now: type) -> str:
    if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
        return ""
    given, named = range(1, len(call.args) + 1), {k.arg: k.arg for k in call.keywords if k.arg is not None}
    why = ""
    for before, after in zip(_signatures(was), _signatures(now), strict=True):
        if before is None or after is None:
            continue
        try:
            held = before.bind(None, *given, **named).arguments
        except TypeError:
            return ""  # it built nothing before either
        try:
            holds = after.bind(None, *given, **named).arguments
        except TypeError:
            return REFUSED
        goes_to = {value: name for name, value in holds.items() if value is not None}  # None: the object itself
        for name, value in held.items():
            other = goes_to.get(value, name)
            # a field that is only renamed takes what its place in the call gives it, as before
            if other != name and (name in after.parameters or other in before.parameters):
                why = why or f"what it gives for `{name}` goes to `{other}` now"
    return why


def _own(self: object, *args: object, **kwargs: object) -> None:
    """Stands for every function that a class defines itself."""


@dataclass
class _Side:
    """The classes as one side of the diff has them."""

    head: _Head
    old: bool
    _modules: dict[str, Module | None] = field(default_factory=dict)
    _copies: dict[str, type | Exception | None] = field(default_factory=dict)

    def copy_of(self, cid: str) -> type | Exception | None:
        """The empty copy; the error with which Python refuses the class statement; None when the text does not settle it."""
        if cid not in self._copies:
            self._copies[cid] = None  # where the bases lead back to the class
            try:
                self._copies[cid] = self._copy(cid)
            except _Unread:
                pass
        return self._copies[cid]

    def _statement(self, cid: str) -> tuple[Module, ast.ClassDef] | None:
        path, qual, _ = cid.rsplit(":", 2)
        changed = self.head.diff.by_new().get(path) if self.old else None
        if changed is None:
            return self.head._statement(cid)
        if path not in self._modules:
            source = self.head.side.before(changed.old_path) if changed.old_path else None
            self._modules[path] = _parsed(path, source) if source is not None else None
        module = self._modules[path]
        return (module, module.classes[qual]) if module is not None and qual in module.classes else None

    def _copy(self, cid: str) -> type | Exception:
        said = self._statement(cid)
        if said is None:
            raise _Unread
        module, node = said
        at = module.place[id(node)]
        if any(k.arg != "metaclass" or module.origin(k.value, at) != "abc.ABCMeta" for k in node.keywords):
            raise _Unread
        bases = [base for written in node.bases if (base := self._base(module, written, at)) is not None]
        broken = next((base for base in bases if isinstance(base, Exception)), None)
        if broken is not None:
            return broken
        options = self._dataclass_options(module, node, at)
        names, hints = self._body(module, node, Place((*at.scopes, node)))
        names |= {"__annotations__": hints, "__module__": __name__}
        try:
            copy = types.new_class(node.name, tuple(bases), {}, lambda space: space.update(names))
            for given in options:
                copy = dataclass(**given)(copy)
        except (TypeError, ValueError, AttributeError) as error:  # what Python raises for a class statement that it refuses
            return error
        return copy

    def _base(self, module: Module, written: ast.expr, at: Place) -> object | None:
        """The copy of a base of the repository, or the standard library's own class; None for one that has no say in how
        an object is built (``abc.ABC``, ``typing.Generic[T]``)."""
        thing = self.head._base(module, written, at)
        if thing is not None and thing.what == "class":
            copy = self.copy_of(thing.id)
            if copy is None:
                raise _Unread
            return copy
        name = module.origin(written.value if isinstance(written, ast.Subscript) else written, at) or ""
        if name == "typing.NamedTuple":
            return typing.NamedTuple
        where, _, last = name.rpartition(".")
        found = getattr(_ASKED.get(where), last, None)
        if not isinstance(found, type):
            raise _Unread
        if found.__init__ is object.__init__ and found.__new__ is object.__new__:
            return None
        if type(found) not in (type, abc.ABCMeta):
            raise _Unread  # an ``enum.Enum``: its metaclass decides what a class body means
        return found

    def _dataclass_options(self, module: Module, node: ast.ClassDef, at: Place) -> list[dict[str, bool]]:
        out = []
        for decorator in reversed(node.decorator_list):
            call = decorator if isinstance(decorator, ast.Call) else None
            name = module.origin(call.func if call is not None else decorator, at)
            if name == "dataclasses.dataclass":
                out.append({k.arg or "": _constant(k.value) for k in call.keywords} if call is not None else {})
            elif name not in _ADDS_NO_PLAIN_NAME:
                raise _Unread
        return out

    def _body(self, module: Module, node: ast.ClassDef, at: Place) -> tuple[dict[str, object], dict[str, object]]:
        """What the class statement binds, and the annotated names in their order."""
        names: dict[str, object] = {}
        hints: dict[str, object] = {}
        for said in node.body:
            if isinstance(said, DEFS):
                names[said.name] = _own
            elif isinstance(said, ast.AnnAssign) and isinstance(said.target, ast.Name):
                hints[said.target.id] = _hint(module, said.annotation, at)
                if said.value is not None:
                    names[said.target.id] = self._value(module, said.value, at)
            elif isinstance(said, ast.Assign):
                names |= {
                    t.id: self._value(module, said.value, at)
                    for t in said.targets
                    if isinstance(t, ast.Name) and (t.id == "__hash__" or not t.id.startswith("__"))
                }
            elif any(isinstance(inner, ast.AnnAssign) for inner in own_nodes(ast.Module([said], []))):
                raise _Unread  # a field under a condition
        return names | {how: _own for how in ("__init__", "__new__") if how in module.bound_in(node)}, hints

    def _value(self, module: Module, value: ast.expr, at: Place) -> object:
        """What stands for a value: a list for one that cannot be hashed, which a dataclass refuses, else None. A
        ``dataclasses.field(...)`` is a real one."""
        if isinstance(value, _UNHASHABLE):
            return []
        if not isinstance(value, ast.Call):
            return None
        called = module.origin(value.func, at) or ""
        if called == "dataclasses.field":
            return self._field(module, value, at)
        thing = self.head.type_of(module, value.func, at)
        if thing is not None and thing.what == "class":
            made: object = self.copy_of(thing.id)
        elif called.partition(".")[0] in sys.stdlib_module_names or called.startswith("builtins."):
            made = getattr(builtins, called.removeprefix("builtins."), None)
        else:
            raise _Unread  # a function may give a ``field`` too
        return [] if isinstance(made, type) and made.__hash__ is None else None

    def _field(self, module: Module, call: ast.Call, at: Place) -> object:
        given: dict[str, typing.Any] = {}  # what ``field`` takes, under its own names
        for k in call.keywords:
            if k.arg is None:
                raise _Unread
            if module.origin(k.value, at) == "dataclasses.MISSING":
                continue
            if k.arg == "default":
                given[k.arg] = self._value(module, k.value, at)
            elif k.arg == "default_factory":
                given[k.arg] = list
            elif k.arg in ("init", "kw_only"):
                given[k.arg] = _constant(k.value)
        return field(**given)


def _constant(node: ast.expr) -> bool:
    if not isinstance(node, ast.Constant):
        raise _Unread
    return bool(node.value)


def _hint(module: Module, node: ast.expr, at: Place) -> object:
    """An annotation that the constructor heeds, ``int`` for any other; also in quotes, where the dataclasses module looks too.
    Under ``from __future__ import annotations`` it finds the quotes themselves there, and takes the name for a field."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        if any(by is not None and by.module == "__future__" for by in module.bound_in(module.tree).get("annotations", ())):
            return int
        try:
            node = parse_python(node.value, mode="eval").body
        except SyntaxError:
            return int
    return _HINTS.get(module.origin(node.value if isinstance(node, ast.Subscript) else node, at), int)
