"""Turn what an agent types for a symbol -- a name, ``Class.method``, or a full id -- into one graph node id."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from code_intel.mcp.serving import ServingGraph
from search.symbols import _PIN_PRIORITY, SymbolIndex, normalize_name_query

#: Candidates listed when a name is ambiguous.
_MAX_CANDIDATES = 8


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
    return f"`{node_id}` [{loc}]"


def resolve_symbol(arg: str, adapter: Any, symbols: SymbolIndex | None) -> Resolution:
    """Resolve ``arg`` to a node id.

    A full id is used as is. A name resolves when one definition is the clear best: the only case-exact, non-test
    definition of the highest kind (classes and functions before methods before constants). Otherwise the
    candidates are listed so the caller can pick one.
    """
    q = normalize_name_query(arg)
    if not q:
        return Resolution(None, "Give a symbol name (e.g. `Cart.add_item`) or an id from search.")
    if adapter.find_node(q) is not None:
        return Resolution(q)

    if symbols is not None:
        ids = [i for i in symbols.exact(q) if symbols.entries[i].kind != "File"]
    elif isinstance(adapter, ServingGraph):
        ids = adapter.named(q)
    else:
        rows = adapter.query(
            "MATCH (n:CodeNode) WHERE n.name = $q AND n.kind <> 'File' RETURN n.id ORDER BY n.id LIMIT 50", {"q": q}
        )
        ids = [r[0] for r in rows]

    if not ids:
        return Resolution(None, f"No symbol named `{q}`. Use search to find it by words or a pasted line.")
    if len(ids) == 1:
        return Resolution(ids[0])

    def rank(node_id: str) -> tuple:
        if symbols is None:
            return (0,)
        e = symbols.entries[node_id]
        return (q not in (e.name, e.key), e.is_test, _PIN_PRIORITY.get(e.kind, 9))

    best, runner_up = rank(ids[0]), rank(ids[1])
    others = ids[1 : 1 + _MAX_CANDIDATES]
    if symbols is not None and best < runner_up and best[:2] == (False, False):
        more = f" (+{len(ids) - 1 - len(others)} more)" if len(ids) - 1 > len(others) else ""
        note = f"`{q}` resolved to {_ref(symbols, ids[0])}. Also named `{q}`: " + ", ".join(
            _ref(symbols, i) for i in others
        ) + more + "\n\n"
        return Resolution(ids[0], note, ids)
    listed = "\n".join(f"{n}. {_ref(symbols, i)}" for n, i in enumerate(ids[:_MAX_CANDIDATES], 1))
    more = f"\n(+{len(ids) - _MAX_CANDIDATES} more)" if len(ids) > _MAX_CANDIDATES else ""
    return Resolution(None, f"`{q}` names {len(ids)} symbols. Call again with one of these ids:\n\n{listed}{more}", ids)
