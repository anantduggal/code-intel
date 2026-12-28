"""Call tracing: type text."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from code_intel.constants import NodeKind
from pipeline.py_declared_types import holds_class as _is_type_of
from pipeline.py_declared_types import split_top_level as _split_top_level

if TYPE_CHECKING:
    from pipeline._call_tracing.imports import _Own
    from pipeline._call_tracing.model import _Kept


_TYPE_WRAPPERS = frozenset({"Optional", "Union", "ClassVar", "Final", "Type", "type", "Annotated"})


def _normalized_union(ann: str) -> str:
    """The type text without ``Optional``, ``ClassVar``, ``Final`` and ``None`` around it: ``ClassVar[type[T]]`` is
    ``type[T]``."""
    ann = _unwrap_optional(ann)
    m = re.match(r"^(?:[\w.]*\.)?(?:ClassVar|Final)\[(.*)\]$", ann, re.DOTALL)
    return _unwrap_optional(m[1]) if m is not None else ann


def _local_class_name(ann: str, local: Mapping[str, str] | None) -> bool:
    name = _normalize_annotation(ann) if local else None
    return name is not None and name.partition(".")[0] in (local or ())


def _normalize_annotation(ann: str) -> str | None:
    """The one class an annotation names, or None.

    ``Optional[T]``, ``t.Optional["T"]``, ``T | None``, ``Union[T, None]``, ``ClassVar[T]``, ``Final[T]``,
    ``Type[T]``, ``Annotated[T, ...]`` -> ``T``; ``T[X]`` -> ``T``. Two or more classes -> None.
    """
    ann = ann.strip().strip("'\"").strip()
    for _ in range(4):
        m = re.match(r"^([\w.]+)\[(.*)\]$", ann, re.DOTALL)
        if m is None or m.group(1).rsplit(".", 1)[-1] not in _TYPE_WRAPPERS:
            break
        args = [a.strip().strip("'\"").strip() for a in _split_top_level(m.group(2))]
        if m.group(1).rsplit(".", 1)[-1] == "Annotated":
            args = args[:1]
        args = [a for a in args if a != "None"]
        if len(args) != 1:
            return None
        ann = args[0]
    if "|" in ann:
        parts = [x.strip().strip("'\"") for x in ann.split("|") if x.strip() != "None"]
        if len(parts) != 1:
            return None
        ann = parts[0]
    ann = ann.strip("'\"").split("[", 1)[0].strip()
    if not ann or not all(part.isidentifier() for part in ann.split(".")):
        return None
    return ann


_UNION_HEADS = frozenset({"Union", "Optional"})


def _union_members(ann: str, depth: int = 0) -> list[str]:
    """The member type texts of a union, ``None`` left out: ``Union[A, B]``, ``Optional[A]``, ``A | B``, nested or
    quoted. Any other type text is its own one member."""
    ann = ann.strip().strip("'\"").strip()
    m = re.match(r"^([\w.]+)\[(.*)\]$", ann, re.DOTALL)
    if m is not None and m.group(1).rsplit(".", 1)[-1] in _UNION_HEADS:
        parts = _split_top_level(m.group(2))
    else:
        parts = _split_top_level(ann, "|")
    if (len(parts) == 1 and parts[0] == ann) or depth > 4:
        return [] if ann == "None" else [ann]
    return [x for p in parts for x in _union_members(p, depth + 1)]


_ELEMENT_CONTAINERS = frozenset(
    {
        "list",
        "List",
        "set",
        "Set",
        "frozenset",
        "FrozenSet",
        "Sequence",
        "MutableSequence",
        "Iterable",
        "Iterator",
        "Generator",
        "AsyncIterable",
        "AsyncIterator",
        "AsyncGenerator",
        "Collection",
        "AbstractSet",
        "MutableSet",
        "deque",
        "Deque",
        "Reversible",
        "KeysView",
    }
)


def _unwrap_optional(ann: str) -> str:
    """``Optional[C]`` / ``C | None`` -> ``C`` (up to 3 layers), quotes stripped."""
    ann = ann.strip().strip("'\"").strip()
    for _ in range(3):
        m = re.match(r"^(?:[\w.]*\.)?Optional\[(.*)\]$", ann, re.DOTALL)
        if m is not None:
            ann = m.group(1).strip().strip("'\"")
            continue
        parts = [p for p in _split_top_level(ann, "|") if p != "None"] if "|" in ann else None
        if parts is not None and len(parts) == 1:
            ann = parts[0]
            continue
        break
    return ann


def _element_type(ann: str) -> str | None:
    """What iterating an ``ann`` yields: ``list[T]``, ``Iterator[T]``, ``Generator[T, ...]``, ``tuple[T, ...]``."""
    m = re.match(r"^([\w.]+)\[(.*)\]$", _unwrap_optional(ann), re.DOTALL)
    if m is None:
        return None
    base, args = m.group(1).rsplit(".", 1)[-1], _split_top_level(m.group(2))
    if base in _ELEMENT_CONTAINERS and args:
        return args[0]
    if base in _INDEXED_BY_KEY and len(args) == 2:  # its keys
        return args[0]
    if base in ("tuple", "Tuple") and len(args) == 2 and args[1] == "...":
        return args[0]
    return None


#: What awaiting gives: the number of arguments of the type, and which of them it is, by its full name.
_AWAITED = {
    **dict.fromkeys(("typing.Awaitable", "typing_extensions.Awaitable", "collections.abc.Awaitable"), (1, 0)),
    **dict.fromkeys(("asyncio.Future", "asyncio.Task"), (1, 0)),
    **dict.fromkeys(("typing.Coroutine", "typing_extensions.Coroutine", "collections.abc.Coroutine"), (3, 2)),
}


def _awaited_type(ann: str, full_name: Callable[[str], str | None]) -> str | None:
    """What awaiting a declared ``ann`` gives: T of ``Awaitable[T]``, ``Future[T]``, ``Task[T]``, ``Coroutine[Y, S, T]``;
    ``full_name`` says what a name is where ``ann`` is written."""
    m = re.match(r"^([\w.]+)\[(.*)\]$", _unwrap_optional(ann), re.DOTALL)
    args = _split_top_level(m[2]) if m is not None else []
    number, given = _AWAITED.get(full_name(m[1]) or "", (0, 0)) if m is not None else (0, 0)
    return args[given] if args and len(args) == number else None


#: What makes a generator function one whose calls a ``with`` statement can enter (the documentation of ``contextlib``).
_MAKE_MANAGERS = frozenset({"contextlib.contextmanager", "contextlib.asynccontextmanager"})


#: https://docs.python.org/3/library/contextlib.html#contextlib.ContextDecorator
_OVER_A_DEF = frozenset({"contextlib.ContextDecorator", "contextlib.AsyncContextDecorator"})


#: Types of a value that gives its first argument when it is entered (the documentation of ``contextlib`` and ``typing``).
_MANAGERS = frozenset(
    {
        "contextlib.AbstractContextManager",
        "contextlib.AbstractAsyncContextManager",
        "typing.ContextManager",
        "typing.AsyncContextManager",
        "typing_extensions.ContextManager",
        "typing_extensions.AsyncContextManager",
    }
)


def _entered_type(ann: str, full_name: Callable[[str], str | None]) -> str | None:
    """What entering a declared ``ann`` gives: T of ``ContextManager[T]``; ``full_name`` as in ``_awaited_type``."""
    m = re.match(r"^([\w.]+)\[(.*)\]$", _unwrap_optional(ann), re.DOTALL)
    return _split_top_level(m[2])[0] if m is not None and full_name(m[1]) in _MANAGERS else None


_INDEXED_BY_POSITION = frozenset({"list", "List", "Sequence", "MutableSequence", "deque", "Deque"})


_INDEXED_BY_KEY = frozenset({"dict", "Dict", "Mapping", "MutableMapping", "defaultdict", "DefaultDict", "OrderedDict"})


def _subscript_type(ann: str) -> str | None:
    """What ``x[k]`` gives for a declared ``ann``: ``list[T]``/``Sequence[T]``/``tuple[T, ...]`` -> T,
    ``dict[K, V]``/``Mapping[K, V]`` -> V (an ``Optional`` around the container unwrapped)."""
    m = re.match(r"^([\w.]+)\[(.*)\]$", _unwrap_optional(ann), re.DOTALL)
    if m is None:
        return None
    base, args = m.group(1).rsplit(".", 1)[-1], _split_top_level(m.group(2))
    if base in _INDEXED_BY_POSITION and len(args) == 1:
        return args[0]
    if base in _INDEXED_BY_KEY and len(args) == 2:
        return args[1]
    if base in ("tuple", "Tuple") and len(args) == 2 and args[1] == "...":
        return args[0]
    return None


_MAPPING_RETURNS = {
    "get": "{v}",
    "pop": "{v}",
    "setdefault": "{v}",
    "values": "list[{v}]",
    "items": "list[tuple[{k}, {v}]]",
    "copy": "{ann}",
}


_COLLECTION_RETURNS = {"pop": "{t}", "copy": "{ann}"}


_POPPED_COLLECTIONS = _INDEXED_BY_POSITION | {"set", "Set", "MutableSet"}


def _container_method_type(ann: str, method: str) -> str | None:
    """What ``x.method(...)`` gives for an x declared ``ann``, for the stdlib container methods that hand back an
    item: a mapping's ``get``/``pop``/``setdefault`` -> V, ``values()`` -> a list of V, ``items()`` -> a list of
    ``tuple[K, V]``; a list's or set's ``pop()`` -> T; ``copy()`` -> ``ann``. Any other type or method -> None."""
    ann = _unwrap_optional(ann)
    m = re.match(r"^([\w.]+)\[(.*)\]$", ann, re.DOTALL)
    if m is None:
        return None
    base, args = m.group(1).rsplit(".", 1)[-1], _split_top_level(m.group(2))
    if base in _INDEXED_BY_KEY and len(args) == 2:
        found = _MAPPING_RETURNS.get(method)
        return found.format(k=args[0], v=args[1], ann=ann) if found else None
    found = _COLLECTION_RETURNS.get(method) if base in _POPPED_COLLECTIONS and len(args) == 1 else None
    return found.format(t=args[0], ann=ann) if found else None


def _slices_to_itself(ann: str) -> bool:
    """Whether ``x[i:j]`` has ``ann``'s own type: a list or sequence of T, or a ``tuple[T, ...]``."""
    m = re.match(r"^([\w.]+)\[(.*)\]$", _unwrap_optional(ann), re.DOTALL)
    if m is None:
        return False
    base, args = m.group(1).rsplit(".", 1)[-1], _split_top_level(m.group(2))
    return (base in _INDEXED_BY_POSITION - {"deque", "Deque"} and len(args) == 1) or (
        base in ("tuple", "Tuple") and len(args) == 2 and args[1] == "..."
    )


def _holds_class(hint: list[str]) -> bool:
    """Whether an ``attr_types`` hint says that the attribute holds a class itself."""
    return hint[0] == "annotation" and _is_type_of(hint[1])


def _callable_return(ann: str) -> str | None:
    """What calling a value declared ``Callable[[A, B], R]`` / ``Callable[..., R]`` gives: ``R`` (an ``Optional``
    around the ``Callable`` unwrapped); any other annotation -> None."""
    m = re.match(r"^([\w.]+)\[(.*)\]$", _unwrap_optional(ann), re.DOTALL)
    if m is None or m.group(1).rsplit(".", 1)[-1] != "Callable":
        return None
    args = _split_top_level(m.group(2))
    return args[1] if len(args) == 2 else None


def _written_with(ann: str) -> tuple[str, list[str]]:
    """``("Callable", ["[A]", "R"])`` of ``Callable[[A], R]``; ("", []) for a type without arguments."""
    m = re.match(r"^([\w.]+)\[(.*)\]$", ann, re.DOTALL)
    return (m.group(1), _split_top_level(m.group(2))) if m is not None else ("", [])


def _with_any(ann: str, name: str, beside: bool = False) -> str:
    """``ann`` with ``typing.Any`` wherever ``name`` stands alone, as in ``dict[str, T]``. ``beside`` another in a union, ``Iterator[T | Order]``, it stays."""
    ann = ann.strip().strip("'\"").strip()
    beside = beside or len(_union_members(ann)) > 1
    parts = []
    for part in _split_top_level(ann, "|"):
        head, args = _written_with(part)
        if args:
            in_union = beside and head.rsplit(".", 1)[-1] in _UNION_HEADS
            part = f"{head}[{', '.join(_with_any(arg, name, in_union) for arg in args)}]"
        parts.append("typing.Any" if part.strip("'\"") == name and not beside else part)
    return " | ".join(parts)


def _tuple_item(ann: str, index: int) -> str | None:
    """Element ``index`` of a ``tuple[A, B]`` / ``Tuple[A, B]`` annotation (not ``tuple[A, ...]``)."""
    m = re.match(r"^(?:[\w.]*\.)?(?:tuple|Tuple)\[(.*)\]$", ann.strip().strip("'\""), re.DOTALL)
    if m is None:
        return None
    items = _split_top_level(m.group(1))
    if "..." in items or index >= len(items):
        return None
    return items[index]


def _taken_from(imp: Mapping[str, Any]) -> str:
    """What an import record takes its names from, as written: ``a.b``, ``..m``."""
    return "." * (imp.get("dot_count") or 0) + (imp.get("module_path") or "")


_CALL_METHOD = f".__call__:{NodeKind.METHOD}"


#: So many answers are worked out one inside another, each of them in a dozen frames of Python's stack or two (``_ClassResolver._from_the_ground``).
_DEEP = 16


@dataclass(frozen=True, eq=False)
class _Asked:
    """An answer that is being worked out (``_ClassResolver._memo``), and all that it takes to begin it again."""

    this: tuple[int, object]
    cache: dict[Any, _Kept]
    key: Any
    own: _Own  # the imports that count there
    work: Callable[[], Any]


class _First(BaseException):
    """``asked`` has to be worked out before what needs it. No ``Exception``: it is nobody's on the way, and no error."""

    def __init__(self, asked: _Asked) -> None:
        super().__init__(asked.key)
        self.asked = asked
