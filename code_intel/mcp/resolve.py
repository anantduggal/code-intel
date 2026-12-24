"""Turn what an agent types for a symbol -- a name, ``Class.method``, or a full id -- into one graph node id."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from code_intel.constants import ASIDE_KINDS
from code_intel.db import among
from code_intel.mcp.serving import ServingGraph
from search.symbols import SymbolIndex, normalize_name_query, pin_priority

#: Candidates listed when a name is ambiguous.
_MAX_CANDIDATES = 8

#: A group as the search answer shows it, so a pasted row resolves: its name (in backticks or not), then its kind and,
#: for a process, its entry point's id: "shop (cancel) (Community)", "`checkout` (Process, entry `api.py:checkout:Function`)".
_SHOWN_GROUP = re.compile(r"^`*(?P<name>.+?)`* \((?P<kind>Community|Process)(?:, entry (?P<entry>[^)]*))?\)$")


@dataclass
class Resolution:
    node_id: str | None
    #: Shown before the answer (resolved with alternatives) or instead of it (not found / ambiguous).
    message: str = ""
    candidates: list[str] = field(default_factory=list)


def _ref(symbols: SymbolIndex | None, node_id: str) -> str:
    e = symbols.get(node_id) if symbols is not None else None
    if e is None:
        return f"`{node_id}`"
    loc = f"{e.file_path}:{e.start_line}" if e.start_line is not None else e.file_path
    return f"`{node_id}` [{loc}]" if loc else f"`{node_id}`"


def _groups(q: str, symbols: SymbolIndex | None) -> list[str]:
    """The communities and processes ``q`` names: by their exact name, or as the search answer shows one."""
    if symbols is None:
        return []
    if m := _SHOWN_GROUP.match(q):
        ids = symbols.groups_named(m["name"], m["kind"])
        if m["entry"]:  # a process's id is its entry point's id behind "process:"
            ids = [i for i in ids if i == f"process:{m['entry'].strip('` ')}"] or ids
        if ids:
            return ids
    return symbols.groups_named(q)


def _listed(q: str, ids: list[str], symbols: SymbolIndex | None) -> Resolution:
    """``q`` names several nodes: list them, so the caller can pass one's id."""
    listed = "\n".join(f"{n}. {_ref(symbols, i)}" for n, i in enumerate(ids[:_MAX_CANDIDATES], 1))
    more = f"\n(+{len(ids) - _MAX_CANDIDATES} more)" if len(ids) > _MAX_CANDIDATES else ""
    return Resolution(None, f"`{q}` names {len(ids)} symbols. Call again with one of these ids:\n\n{listed}{more}", ids)


def resolve_symbol(arg: str, adapter: Any, symbols: SymbolIndex | None) -> Resolution:
    """Resolve ``arg`` to a node id.

    A full id is used as is, and ``path:name`` is the name in that file. A name resolves when one definition is the clear best: the only case-exact, non-test
    definition of the highest kind (classes and functions before methods before constants). Otherwise the
    candidates are listed so the caller can pick one.

    A community or process resolves by its exact name, or as the search answer shows it ("shop (cancel) (Community)"),
    when no definition has that name. A definition keeps a name it shares with a group (a process is named after its
    entry point), and the answer then names the groups too, by id.
    """
    q = normalize_name_query(arg)
    if not q:
        return Resolution(None, "Give a symbol name (e.g. `Cart.add_item`) or an id from search.")
    if adapter.find_node(q) is not None:
        return Resolution(q)
    groups = _groups(q, symbols)
    ids = _named(q, adapter, symbols) or _in_file(q, adapter, symbols)
    if not ids:
        return _group_or_nothing(q, groups, symbols)
    also = _also_groups(q, groups, symbols)
    if len(ids) == 1:
        return Resolution(ids[0], also)
    if symbols is not None and _clear_best(q, ids, symbols):
        return _resolved_with_alternatives(q, ids, symbols, also)
    return _listed(q, ids + groups, symbols)


def _named(q: str, adapter: Any, symbols: SymbolIndex | None) -> list[str]:
    """The ids of the definitions named ``q``, no File and none of `ASIDE_KINDS`: best first from the symbol index when there is one, else
    sorted by id from the serving graph or the database."""
    if symbols is not None:
        return [i for i in symbols.exact(q) if symbols.entries[i].kind != "File"]
    if isinstance(adapter, ServingGraph):
        return adapter.named(q)
    left_out = ["File", *(kind.value for kind in ASIDE_KINDS)]
    rows = adapter.query(f"SELECT id FROM CodeNode WHERE name = :q AND kind NOT {among('left_out')} ORDER BY id", {"q": q, "left_out": left_out})
    return [r[0] for r in rows]


def _in_file(q: str, adapter: Any, symbols: SymbolIndex | None) -> list[str]:
    """The definitions that ``path:name`` means: those of the name in that file. The end of its path is enough."""
    path, _, name = q.partition(":")
    return [i for i in _named(name, adapter, symbols) if f"/{i.split(':')[0]}".endswith(f"/{path}")] if path and name else []


def _group_or_nothing(q: str, groups: list[str], symbols: SymbolIndex | None) -> Resolution:
    """No definition has the name: the one group that does, a list of the groups, or "no symbol"."""
    if len(groups) == 1:
        return Resolution(groups[0])
    if groups:
        return _listed(q, groups, symbols)
    return Resolution(None, f"No symbol named `{q}`. Use search to find it by words or a pasted line.")


def _also_groups(q: str, groups: list[str], symbols: SymbolIndex | None) -> str:
    """A line naming, by id, the groups that share the name with a definition; ``""`` when none does."""
    if not groups:
        return ""
    shared = ", ".join(_ref(symbols, i) for i in groups[:_MAX_CANDIDATES])
    return f"`{q}` also names {len(groups)} group(s): {shared}. Pass one's id for it.\n\n"


def _clear_best(q: str, ids: list[str], symbols: SymbolIndex) -> bool:
    """The first candidate is case-exact, not a test, and ranks strictly above the second."""

    def rank(node_id: str) -> tuple:
        e = symbols.entries[node_id]
        return (q not in (e.name, e.key), e.is_test, pin_priority(e.id, e.kind))

    best = rank(ids[0])
    return best < rank(ids[1]) and best[:2] == (False, False)


def _resolved_with_alternatives(q: str, ids: list[str], symbols: SymbolIndex, also: str) -> Resolution:
    """The first candidate, with a note naming up to ``_MAX_CANDIDATES`` of the others, then ``also``."""
    others = ids[1 : 1 + _MAX_CANDIDATES]
    more = f" (+{len(ids) - 1 - len(others)} more)" if len(ids) - 1 > len(others) else ""
    resolved = f"`{q}` resolved to {_ref(symbols, ids[0])}. Also named `{q}`: "
    return Resolution(ids[0], resolved + ", ".join(_ref(symbols, i) for i in others) + more + "\n\n" + also, ids)
