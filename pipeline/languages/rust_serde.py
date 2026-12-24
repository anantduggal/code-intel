"""The functions that serde calls for `#[serde(with = "path")]` on a field or a variant.

The derive writes the calls `path::serialize(..)` and `path::deserialize(..)` (https://serde.rs/field-attrs.html#with), and no code of the
project names them. The path is found as the code writes it: a module, one that only hands the two on, or a type with both. Which of the two is
called is said by the derives of the type: `Serialize` calls the first, `Deserialize` the second. ``serde`` is a helper attribute of these
derives and cannot be renamed, so the derive is the one that is looked up through the imports. Where none can be read, as when an attribute
macro adds it, nobody can say which of the two is called.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import TYPE_CHECKING, NamedTuple

from pipeline.languages.rust import _args
from pipeline.languages.rust_macros import AttributeMacros, _paths

if TYPE_CHECKING:
    from pipeline.languages.rust import Item, Module, _RepoState

_WITH = re.compile(r'with\s*=\s*r?(#*)"([^"]*)"\1')
_GENERICS = re.compile(r"(?:::)?\s*<.*>", re.DOTALL)
_CALLS = {"Serialize": "serialize", "Deserialize": "deserialize"}  # derive -> the function of the path that it calls
_SKIPS = {"Serialize": {"skip", "skip_serializing"}, "Deserialize": {"skip", "skip_deserializing"}}  # the field is left out: no call
_SERDE = frozenset({"serde", "serde_derive", "serde_core"})


class SerdeCalls(NamedTuple):
    """By node id: why a function is in use, or why nobody can say."""

    roots: dict[str, str]
    unsure: dict[str, str]


def serde_calls(st: _RepoState, graph, macros: AttributeMacros) -> SerdeCalls:
    found = SerdeCalls({}, {})
    for node_id, item in st.items.items():
        named = list(_with(item)) if item.inner_attributes else []
        if not named:
            continue
        node = graph.get_node(node_id)
        sure, open_ones = _derives(st, macros, item.module, node.decorators or ())
        for path, skipped, line in named:
            where = f"{st.files[node.file_path].rel}:{line}"
            for derive, function in _CALLS.items():
                if derive in skipped:
                    continue
                for called in _functions(st, item.module, (*path, function)):
                    if derive in sure:
                        found.roots.setdefault(called.node_id, f"alive_reference: serde calls it for `with` at {where}")
                    elif derive in open_ones or not sure:
                        found.unsure.setdefault(called.node_id, f"`with` at {where} names it, and the derive that may call it is not known")
    return found


def _with(item: Item) -> Iterator[tuple[tuple[str, ...], set[str], int]]:
    """(path, the derives that leave the field out, line) of each `with` in a `serde` attribute of a type's fields and variants."""
    for attribute, line in item.inner_attributes:
        for name, args in _paths([attribute]):
            given = [arg.strip() for arg in _args(args)] if name == ("serde",) else []
            for with_path in filter(None, map(_WITH.fullmatch, given)):
                path = tuple(part.strip() for part in _GENERICS.sub("", with_path[2]).split("::"))
                yield path, {derive for derive, skips in _SKIPS.items() if skips.intersection(given)}, line


def _derives(st: _RepoState, macros: AttributeMacros, module: Module, attributes) -> tuple[set[str], set[str]]:
    """Which of serde's two derives a type has, and which it may have: a derive of that name from a place that cannot be read."""
    sure, open_ones = set(), set()
    assert st.resolver is not None
    for name, args in _paths(attributes):
        for written in _args(args) if name == ("derive",) else ():
            path = tuple(part.strip() for part in written.split("::"))
            target = st.resolver.resolve(module, path, macro=True)
            parts = [part for part in target[1] if part] if target is not None and target[0] == "external" else []
            derive = parts[-1] if parts else path[-1]
            if derive not in _CALLS:
                continue
            origin = {module.crate.deps.get(parts[0], parts[0]), *parts[1:-1]} if parts else set(macros.in_reach(module))
            (sure if origin & _SERDE else open_ones).add(derive)
    return sure, open_ones - sure


def _functions(st: _RepoState, module: Module, path: tuple[str, ...]) -> list[Item]:
    """The function that a path names, and those of the same name beside it under another `cfg`."""
    assert st.resolver is not None
    target = st.resolver.resolve(module, path, ns="value")
    if target is None or target[0] != "item" or target[1].kind not in ("fn", "method"):
        return []
    item = target[1]
    beside = item.owner_item.members if item.owner_item is not None else item.module.items
    return [other for other in beside.get(item.name, ()) if other.kind == item.kind and other.trait == item.trait] or [item]
