"""Turn what an agent types for a symbol -- a name, ``Class.method``, or a full id -- into one graph node id."""

from __future__ import annotations

import itertools
import json
import re
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any

from code_intel.constants import ASIDE_KINDS, EMBEDDED, IS_A_NAME, VARIANTS, NodeKind
from code_intel.db import GIVES_NAMES_OUT, among
from code_intel.mcp.given_out import Given, Way, names_given_out, standing_for
from code_intel.mcp.serving import METADATA, QUALIFIED_NAME, ServingGraph
from code_intel.mcp.tools.context import _query_outgoing_edges
from search.symbols import SymbolIndex, normalize_name_query, pin_priority

#: Candidates listed when a name is ambiguous.
_MAX_CANDIDATES = 8
#: Fields named beside the definition of the same name.
_FIELDS_BESIDE = 3

#: A group as the search answer shows it, so a pasted row resolves: its name (in backticks or not), then its kind and,
#: for a process, its entry point's id: "shop (cancel) (Community)", "`checkout` (Process, entry `api.py:checkout:Function`)".
_SHOWN_GROUP = re.compile(r"^`*(?P<name>.+?)`* \((?P<kind>Community|Process)(?:, entry (?P<entry>[^)]*))?\)$")

#: ``()`` or ``(id)`` behind a path that is typed as a call.
_CALLED = re.compile(r"\([^()]*\)$")
#: What a qualified name can have behind the name of the symbol: ``new#2``, one more of that name in the file, and ``err!``, a macro.
_MARKED = re.compile(r"(?:#\d+|!)$")
#: The number that the graph gives a definition which one file has more than once: ``pick#2``, ``Handle.new#2``, ``Handle#2.raw``. Nobody writes it.
_NUMBER = re.compile(r"#\d+(?=[.:]|$)")
_OF_A_VERSION = re.compile(r"#\d+(?=\.)")
#: Where a path in Rust begins that begins at no name (reference, Path qualifiers).
_FROM_HERE = frozenset({"", "crate", "self", "super"})
#: A part of a path: a name, or ``<Price as Rated>``, a type seen as a trait.
_Part = str | tuple[str, str]


@dataclass
class Resolution:
    node_id: str | None
    #: Shown before the answer (resolved with alternatives) or instead of it (not found / ambiguous).
    message: str = ""
    #: What else the name means: with a ``node_id`` too, where another answer than the best is as good (a field beside its getter).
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

    A full id is used as is, and ``path:name`` or ``path:Class.name`` is the name in that file. A path (``Price::rate``) is followed as its
    language does (`by_path`). A name resolves when one definition is the clear best: the only case-exact, non-test
    definition of the highest kind (classes and functions before methods before constants). Otherwise the
    candidates are listed so the caller can pick one.

    A community or process resolves by its exact name, or as the search answer shows it ("shop (cancel) (Community)"),
    when no definition has that name. A definition keeps a name it shares with a group (a process is named after its
    entry point), and the answer then names the groups too, by id. In the same way a field resolves by the name that no other has.
    """
    q = normalize_name_query(arg)
    if not q:
        return Resolution(None, "Give a symbol name (e.g. `Cart.add_item`) or an id from search.")
    if adapter.find_node(q) is not None:
        return Resolution(q)
    groups = _groups(q, symbols)
    ids, names = _defined_as(q, adapter, symbols)
    ids = with_versions(q, ids, adapter)
    fields, whence = fields_meant(q, adapter) if not ids and not groups else ([], "")
    if not fields and not groups:
        ids = ids or names
    if not ids:
        if len(fields) == 1:
            return Resolution(fields[0], whence)
        if not fields and not groups and (there := elsewhere(q, adapter, symbols)):
            return Resolution(None, there)
        return _listed(q, fields, symbols) if fields else _group_or_nothing(q, groups, symbols)
    also = _also_groups(q, groups, symbols) + also_fields(q, adapter)
    if len(ids) == 1:
        both = fields_beside(q, adapter)
        return Resolution(ids[0], also, [*ids, *both] if both else [])
    fields = fields_beside(q, adapter) if are_versions(ids) else []
    if symbols is not None and _clear_best(q, ids, symbols):
        best = _resolved_with_alternatives(q, ids, symbols, also)
        return Resolution(best.node_id, best.message, best.candidates + fields)
    return _listed(q, ids + fields + groups, symbols)


def _named(q: str, adapter: Any, symbols: SymbolIndex | None) -> list[str]:
    """The ids of the definitions named ``q``, no File and none of `ASIDE_KINDS`: best first from the symbol index when there is one, else
    sorted by id from the serving graph or the database. ``pick#2`` is the one of that number."""
    if m := re.search(r"#\d+$", q):
        return [i for i in _named(q[: m.start()], adapter, symbols) if i.rsplit(":", 2)[1].endswith(m[0])]
    if symbols is not None:
        return [i for i in symbols.exact(q) if symbols.entries[i].kind != "File"]
    if isinstance(adapter, ServingGraph):
        return adapter.named(q)
    left_out = ["File", *(kind.value for kind in ASIDE_KINDS)]
    rows = adapter.query(f"SELECT id FROM CodeNode WHERE name = :q AND kind NOT {among('left_out')} ORDER BY id", {"q": q, "left_out": left_out})
    return [r[0] for r in rows]


def _defined_as(q: str, adapter: Any, symbols: SymbolIndex | None) -> tuple[list[str], list[str]]:
    """The definitions that ``q`` means: by their name, in a file, or as their language writes a path. And the constants that are only a name for
    what they hold (``IS_A_NAME``) where nothing else is found: who asks for ``Bar`` means that one, and not the ``const Bar = lazy(..)`` of another file."""
    names: list[str] = []
    for ids in (each() for each in (lambda: _named(q, adapter, symbols), lambda: in_file(q, adapter, symbols), lambda: by_path(q, adapter))):
        only = only_names(ids, adapter)
        if len(only) < len(ids):
            return [i for i in ids if i not in only], []
        names = names or ids
    return [], names


def only_names(ids: list[str], adapter: Any) -> set[str]:
    """Those of these that are constants and only a name for what they hold (``IS_A_NAME``)."""
    constants = {i: node[METADATA] for i in ids if i.endswith(f":{NodeKind.CONSTANT}") and (node := adapter.find_node(i)) is not None}
    return {i for i, metadata in constants.items() if IS_A_NAME in json.loads(metadata or "{}")}


def with_versions(q: str, ids: list[str], adapter: Any) -> list[str]:
    """With what a path or a name in a file found in Rust its other versions: a file can define one path twice, mostly under two ``cfg``s, and
    the graph gives the second a number. A name that has one means that version alone, and a bare name has found them all."""
    if _NUMBER.search(q) or not ("." in q or ":" in q):
        return ids
    here = {_NUMBER.sub("", i): node[1] for i in ids if _is_rust(i) and (node := adapter.find_node(i)) is not None}
    more = (i for name in sorted(set(here.values())) for i in _named(name, adapter, None) if _NUMBER.sub("", i) in here)
    return list(dict.fromkeys((*ids, *more)))


def are_versions(ids: Collection[str]) -> bool:
    """Whether these are the versions that one file of Rust has of one path."""
    return len(ids) > 1 and len({_NUMBER.sub("", i) for i in ids}) == 1 and all(map(_is_rust, ids))


def without_number(node_id: str) -> str:
    """What the id of a definition says after its file, in Rust without the number of the version: ``Handle.new``."""
    name = node_id.rsplit(":", 2)[1]
    return _NUMBER.sub("", name) if _is_rust(node_id) else name


def _is_rust(node_id: str) -> bool:
    return node_id.rsplit(":", 2)[0].endswith(".rs")


def fields_meant(q: str, adapter: Any) -> tuple[list[str], str]:
    """The fields and variables that ``q`` means (``_fields``), one field alone before every variable, or where a type has it from another
    one, a base or in Go an embedded struct, the field of that one, and a sentence that says so."""
    path, dotted = _path_and_dotted(q)
    owner, _, name = dotted.rpartition(".")
    found = _fields(q, adapter)
    if len(fields := [i for i in found if i.endswith(f":{NodeKind.FIELD}")]) == 1:
        return fields, _beside(q, [i for i in found if i not in fields])
    if found or not owner:
        return found, ""
    types = _meant(_named(owner.rpartition(".")[2], adapter, None), path, owner, adapter)
    seen = set(types)
    while types := [t for t in types if adapter.find_node(_member(t, name, NodeKind.METHOD)) is None]:  # its own method hides the field
        types = [t for t in dict.fromkeys(t for i in types for t in _has_fields_of(i, adapter)) if t not in seen]
        seen.update(types)
        if fields := [f for t in types if adapter.find_node(f := _member(t, name, NodeKind.FIELD)) is not None]:
            declared = ", ".join(f"`{f.rsplit(':', 2)[1]}`" for f in fields)
            return fields, f"`{dotted}` is declared as {declared}: `{owner}` has it from there.\n\n"
    return [], ""


def _fields(q: str, adapter: Any) -> list[str]:
    """The fields and variables named ``total``, ``Cart.total``, also with the module or package before it, or ``path:Cart.total``."""
    path, dotted = _path_and_dotted(q)
    name = dotted.rpartition(".")[2]
    if isinstance(adapter, ServingGraph):
        return _meant(adapter.fields(name), path, dotted, adapter)
    fields = {"name": name, "fields": [kind.value for kind in ASIDE_KINDS]}
    rows = adapter.query(f"SELECT id FROM CodeNode WHERE name = :name AND kind {among('fields')} ORDER BY id", fields)
    return _meant([r[0] for r in rows], path, dotted, adapter)


def _path_and_dotted(q: str) -> tuple[str, str]:
    """The two of ``path:Cart.total``, which Rust writes ``Cart::total`` or ``crate::Cart::total``."""
    path, _, dotted = q.replace("::", ".").rpartition(":")
    names = dotted.split(".")
    while len(names) > 1 and names[0] in _FROM_HERE:
        names = names[1:]
    return path, ".".join(names)


def _meant(ids: list[str], path: str, dotted: str, adapter: Any) -> list[str]:
    """Those whose file ends in ``path``, where there is one, and whose qualified name ends in ``dotted``: in Rust without a number of a version,
    in each version of its type. Elsewhere two types of one name in a file are two things, each in a function of its own."""

    def ends(node_id: str) -> bool:
        name = node_id.rsplit(":", 2)[1]
        if path and not _is_in(node_id, path):
            return False
        qualified = f".{adapter.find_node(node_id)[QUALIFIED_NAME]}".replace("::", ".").replace(":", ".")
        names = (f".{name}", qualified)
        plain = [_OF_A_VERSION.sub("", each) for each in names] if node_id.rsplit(":", 2)[0].endswith(".rs") else []
        return any(each.endswith(f".{dotted}") for each in (*names, *plain))

    return [i for i in ids if ends(i)]


def _member(type_id: str, name: str, kind: NodeKind) -> str:
    return f"{type_id.rpartition(':')[0]}.{name}:{kind}"


def _has_fields_of(type_id: str, adapter: Any) -> list[str]:
    """The bases of a type, and the structs that it embeds: each is a field with the name of its type."""
    links = _query_outgoing_edges(adapter, type_id)
    embedded = [t["id"] for t in links.get("USES_TYPE", ()) if _embeds(type_id, t["name"], adapter)]
    return [*(t["id"] for t in links.get("EXTENDS", ())), *embedded]


def _embeds(type_id: str, name: str, adapter: Any) -> bool:
    """Whether the field ``name`` of a type is a struct that it embeds. ``Item: Item`` is a field like any other."""
    row = adapter.find_node(_member(type_id, name, NodeKind.FIELD))
    return row is not None and EMBEDDED in json.loads(row[METADATA] or "{}")


def fields_beside(q: str, adapter: Any) -> list[str]:
    """The fields that ``Price.rate`` means beside a method: in Rust a getter has the name of its field. Of a name without a type, none."""
    return [i for i in _fields(q, adapter) if i.endswith(f":{NodeKind.FIELD}")] if "." in _path_and_dotted(q)[1] else []


def also_fields(q: str, adapter: Any) -> str:
    """A line for the fields, and one for the variables, that share the name with a definition; ``""`` when none does."""
    both = fields_beside(q, adapter)
    line = f"`{q}` is also a field. Ask {' or '.join(f'`{i}`' for i in both[:_FIELDS_BESIDE])} for who reads and who sets it.\n\n" if both else ""
    return line + _beside(q, [i for i in _fields(q, adapter) if i not in both])


def _beside(q: str, ids: list[str]) -> str:
    lines = ""
    for kind, ask in ((NodeKind.FIELD, "its type"), (NodeKind.VARIABLE, "its file")):
        found = [i.rsplit(":", 2) for i in ids if i.endswith(f":{kind}")]
        shown = ", ".join(f"`{name}` [{path}]" for path, name, _ in found[:_FIELDS_BESIDE])
        more = f" and {len(found) - _FIELDS_BESIDE} more" if len(found) > _FIELDS_BESIDE else ""
        lines += f"`{q}` is also a {kind.lower()}: {shown}{more}. Ask with {ask} for who reads and who sets it.\n\n" if found else ""
    return lines


def by_path(q: str, adapter: Any) -> list[str]:
    """The definitions that a path means: ``cart::Price::rate``, as the code writes it or with dots; its first names may be left out. The type
    arguments in a path and the brackets of a call say nothing of which one is meant."""
    q = q.replace(".", "::")
    if "::" not in q and not _NUMBER.search(q):
        return []
    last = q.rpartition("::")[2]
    if written := [i for i in _called(last, adapter) if f"::{_qualified(i, adapter)}".endswith(f"::{q}")]:
        return written
    parts = _parts(_CALLED.sub("", q))
    way = Way(before=1 if parts[0] == "crate" else None)  # then all of it is there but the name of the crate
    while parts and parts[0] in _FROM_HERE:
        parts = parts[1:]
    if parts and isinstance(parts[0], str):
        parts[0] = parts[0].replace("-", "_")  # a crate, by the name of its package
    return _followed(parts, way, adapter)


def _followed(parts: list[_Part], way: Way, adapter: Any) -> list[str]:
    """What stands under a path, or else under the name that a module gives out, ``pub use``, for its first part: the longest one that leads
    somewhere, with all that it is, for under each `cfg` it can be something else."""
    if found := _written(parts, way, adapter):
        return found
    given = standing_for(parts, way, _names_given_out(adapter))
    for _, same in itertools.groupby(given, key=lambda each: len(each[1])):
        if found := dict.fromkeys(i for stands, rest, further in same for i in _followed([*stands, *rest], further, adapter)):
            return [*found]
    return []


def _written(parts: list[_Part], way: Way, adapter: Any) -> list[str]:
    """What is written under a path, looked up as Rust does (reference, Paths): of a type its own method, else those of the traits that it
    implements, else what these traits write themselves; for a variant its enum."""
    if not parts or not isinstance(name := parts[-1], str):
        return []
    named = [(i, _parts(_qualified(i, adapter))) for i in _called(name, adapter)]
    named = [(i, path) for i, path in named if (len(path) >= len(parts) if way.before is None else len(path) == len(parts) + way.before)]
    for means in (_is_same, _is_of_type):
        if found := [i for i, path in named if all(map(means, parts, path[-len(parts) :]))]:
            return found
    *owner, _ = parts
    return (_written_by_a_trait(owner, name, way, adapter) or _has_variant(owner, name, way, adapter)) if owner else []


def _called(name: str, adapter: Any) -> list[str]:
    return sorted({i for one in {name, _MARKED.sub("", name)} for i in _named(one, adapter, None)})


def _written_by_a_trait(owner: list[_Part], name: str, way: Way, adapter: Any) -> list[str]:
    """``Price::twice`` where only the trait ``Rated`` has a text of it, and `Price` implements that."""
    of_type, of_trait = (owner[-1], "") if isinstance(owner[-1], str) else owner[-1]
    types = [i for i in _written([*owner[:-1], of_type], way, adapter) if "::" in _qualified(i, adapter)]
    traits = {t["id"]: t["name"] for i in types for t in _query_outgoing_edges(adapter, i).get("IMPLEMENTS", ())}
    methods = [_member(i, name, NodeKind.METHOD) for i, trait in sorted(traits.items()) if of_trait in ("", trait)]
    return [i for i in methods if adapter.find_node(i) is not None]


def _has_variant(owner: list[_Part], name: str, way: Way, adapter: Any) -> list[str]:
    """The enum of ``State::Open``: who names a variant uses it."""
    enums = [i for i in _written(owner, way, adapter) if i.endswith(f":{NodeKind.ENUM}")]
    return [i for i in enums if name in json.loads(adapter.find_node(i)[METADATA] or "{}").get(VARIANTS, ())]


def _names_given_out(adapter: Any) -> dict[str, list[Given]]:
    if isinstance(adapter, ServingGraph):
        return adapter.given_out
    return names_given_out([row[0] for row in adapter.query(f"SELECT metadata FROM CodeNode WHERE {GIVES_NAMES_OUT} ORDER BY id", {})])


def _qualified(node_id: str, adapter: Any) -> str:
    node = adapter.find_node(node_id)
    return (node[QUALIFIED_NAME] if node is not None else "") or ""


def _parts(path: str) -> list[_Part]:
    """``a::Bag::<u8>::open`` is a, Bag, open; ``<a::Price<T> as Rated>::rated`` is (Price, Rated), rated."""
    texts, depth = [""], 0
    for piece in re.split(r"(::|[<>])", path):
        depth += (piece == "<") - (piece == ">")
        if piece == "::" and not depth:
            texts.append("")
        else:
            texts[-1] += piece
    parts: list[_Part] = []
    for n, text in enumerate(texts):
        if not text.startswith("<"):
            parts.append(_bare(text))
        elif " as " in text:
            of_type, _, of_trait = text[1:-1].partition(" as ")
            parts.append((_bare(of_type), _bare(of_trait)))
        elif n == 0:  # ``<Price>::new``; behind a name they are its arguments
            parts.append(_bare(text[1:-1]))
    return parts


def _bare(written: str) -> str:
    """The name of a type as it is written: without its path, its arguments, and what a reference to it has in front."""
    return written.partition("<")[0].rpartition("::")[2].rpartition(" ")[2].strip("&*[] ")


def _is_same(asked: _Part, stands: _Part) -> bool:
    return asked == stands


def _is_of_type(asked: _Part, stands: _Part) -> bool:
    return asked == stands or (isinstance(stands, tuple) and stands[0] == asked)


def in_file(q: str, adapter: Any, symbols: SymbolIndex | None = None) -> list[str]:
    """The definitions that ``path:name`` or ``path:Class.name`` means: those in that file. The end of its path is enough."""
    path, name = _file_and_name(q)
    return [i for i in _defined(name, adapter, symbols) if _is_in(i, path)] if path else []


def elsewhere(q: str, adapter: Any, symbols: SymbolIndex | None = None) -> str:
    """For ``path:name`` when that file has no such name: where it is; ``""`` when it is nowhere."""
    path, name = _file_and_name(q)
    there = (_defined(name, adapter, symbols) or _fields(name, adapter)) if path else []
    more = f" and {len(there) - _MAX_CANDIDATES} more" if len(there) > _MAX_CANDIDATES else ""
    return f"`{path}` has no `{name}`. It is in {', '.join(_ref(symbols, i) for i in there[:_MAX_CANDIDATES])}{more}." if there else ""


def _file_and_name(q: str) -> tuple[str, str]:
    """The two of ``path:name``; empty for what has no path, as Rust's ``db::Db::get``."""
    path, _, name = q.partition(":")
    return (path, name.replace("::", ".")) if path and name and not name.startswith(":") else ("", "")


def _defined(name: str, adapter: Any, symbols: SymbolIndex | None) -> list[str]:
    """The definitions of a name or of ``Class.name``, which the graph itself knows by the last name alone."""
    if symbols is not None:
        return _named(name, adapter, symbols)
    return _meant(_named(name.rpartition(".")[2], adapter, None), "", name, adapter)


def _is_in(node_id: str, path: str) -> bool:
    return f"/{node_id.rsplit(':', 2)[0]}".endswith(f"/{path}")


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
