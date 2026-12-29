"""Which direct users of a changed function or type will break, which may not fit any more, and which only use it.

How sure a link is says nothing of that: it takes what became of the declaration (``review/heads.py``). Only the body: they use it, and it may
behave differently. Other parameters: each call is read at its line, as it stands after the change, and breaks only where its language refuses it,
with the reason. What cannot be read, and any other change of the declaration, may not fit.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Collection, Iterable, Iterator, Mapping
from functools import cached_property
from itertools import zip_longest
from pathlib import Path
from typing import Any, NamedTuple

from code_intel.advanced.graphview import as_view
from code_intel.constants import ENUM_MATCHES, GO_POSITIONAL_LITERALS, MEMBER_INSTALLATIONS, STRUCT_LITERALS, EdgeType, NodeKind
from code_intel.db import LINKS, GraphStore
from code_intel.graph import KnowledgeGraph, Place, SurePlace, each_call, places_of, sure_places
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools.impact import (
    _TIER_LIKELY_AFFECTED,
    _TIER_MAY_NEED_TESTING,
    _TIER_MAY_NOT_FIT,
    _TIER_ORDER,
    _TIER_USES_IT,
    _TIER_WILL_BREAK,
    Link,
    _batch_query_callers,
    _stored_into,
    places_between,
)
from code_intel.models import Edge, Node, is_unnamed
from code_intel.pr.bases import Bases, Built
from code_intel.pr.property_values import Attributes
from code_intel.pr.type_parts import go_struct_arity, missing_rust_fields, rust_variants, syntax_at
from code_intel.review.call_fits import READ, Declared, Given, calls_at, declared, fits, is_no_use, named_at
from code_intel.review.checks import Context, Index
from code_intel.review.go_types_same import GoTypes
from code_intel.review.go_uses import new_signature, refuses, signature
from code_intel.review.heads import CLASS, DECLARES, LESS_TO_SET, MODULE, OUTSIDE, SIGNATURES, TYPE_PARAMETERS, WITHIN
from code_intel.review.linemap import Diff
from code_intel.review.made_constructor import given_to_post_init
from code_intel.review.parameters import JS, TS
from code_intel.review.py_names import Module
from code_intel.review.py_names import Place as PythonPlace
from code_intel.review.removed_uses import _Head, head_in_database
from code_intel.review.signatures import (
    SIGNATURE_KEEPING_DECORATORS,
    CallSite,
    Signature,
    bind,
    call_sites,
    decorator_base,
    filled,
    index_calls,
)
from code_intel.review.snapshot import hidden_files, tracked_at, working_files
from code_intel.review.sources import WORKTREE, Snapshot, WorkingFiles, read_blob, read_listed
from code_intel.review.touched import TouchedSymbol
from code_intel.review.ts_built import names_a_class
from code_intel.review.ts_types import Sides, Types
from pipeline.call_tracer import _is_property, _keeps_what_is_set
from pipeline.languages import go, java, rust
from pipeline.languages.go_handover import positional_count
from pipeline.languages.grammars import syntax_tree
from pipeline.languages.of_file import is_python, suffix
from pipeline.source import parse_python

#: Languages in which a type that lacks a method of an interface, or has it with other parameters, does not compile. TypeScript takes one with
#: fewer parameters.
_STRICT = go.SPEC.extensions | java.SPEC.extensions | rust.SPEC.extensions
_INHERITS = (EdgeType.EXTENDS, EdgeType.IMPLEMENTS)
_CALLED = (EdgeType.CALLS, EdgeType.USES_HOOK)  # ``usePrice(3)`` is a call that has a link of its own
_CAN_BE_VOID = re.compile(r"[=|]\s*void\b")
_NOWHERE = Path("/nowhere")  # the folder of a side whose files are read from git


def _places_that_name(
    adapter: GraphStore | ServingGraph, targets: Collection[str], type_parts: dict[tuple[str, str], dict[str, Any]]
) -> dict[tuple[str, str, str], list[SurePlace]]:
    """:func:`places_between`, but of a link that names its target anywhere only the places that do. What is called where a value that is made
    with the target is read (``by_another``) is that value: ``log("x")`` gives ``createLogger`` nothing.

    What stands outside of every function is run by the file, and ``@retry(3)`` or ``export const three = price(3)`` gives the graph two links there:
    the file calls it, and the symbol that is made with it names it. The symbol is told in place of the file, so it calls it, too."""
    at: dict[Link, list[SurePlace]] = {}
    for source, target, via, confidence, metadata in _stored_into(adapter, targets):
        link = Edge(source, target, EdgeType(via), confidence, json.loads(metadata))
        if via == EdgeType.USES_TYPE and any(key in link.metadata for key in (STRUCT_LITERALS, ENUM_MATCHES, GO_POSITIONAL_LITERALS)):
            type_parts[source, target] = link.metadata
        calls = each_call(link)
        named = [call for call in calls if "by_another" not in call.metadata]
        speak = named if 0 < len(named) < len(calls) else [link]
        at[source, target, via] = [place for each in speak for place in sure_places(each.confidence, places_of(each.metadata))]
    of_file = f":{NodeKind.FILE}"
    run = {
        (source.partition(":")[0], target, *place[:2])
        for (source, target, via), places in at.items()
        if source.endswith(of_file) and via in _CALLED
        for place in places
    }
    for (source, target, via), places in [*at.items()]:
        if via == EdgeType.REFERENCES and not source.endswith(of_file):
            calls = [place for place in places if (source.partition(":")[0], target, *place[:2]) in run]
            at.setdefault((source, target, EdgeType.CALLS), []).extend(calls)
            at[source, target, via] = [place for place in places if place not in calls]
    return at


class Verdict(NamedTuple):
    tier: str
    why: str = ""
    is_open: bool = False  # it may be a break, and nobody can tell: a check does not pass it
    rule: str = ""  # the same cause as the graph check, where it can check this verdict too


USES_IT = Verdict(_TIER_USES_IT)
_NAMED = Verdict(_TIER_MAY_NOT_FIT, "its parameters changed, and this names it without calling it")
_BUILDS = ("__init__", "__new__")
_GIVES_NOTHING = CallSite(0, (), star=False, dstar=False, line=0)
_UNREAD = Verdict(_TIER_MAY_NOT_FIT, "its parameters cannot be read here", True)
_SAID = {"fits": _TIER_USES_IT, "refused": _TIER_WILL_BREAK, "open": _TIER_MAY_NOT_FIT}


def _worst(found: Iterable[Verdict]) -> Verdict:
    return min(found, key=lambda one: (_TIER_ORDER.index(one.tier), not one.is_open), default=USES_IT)


def _unless_known(said: Verdict) -> Verdict:
    """Other parameters, and nobody can tell that the call fits: a check does not pass that."""
    return said._replace(is_open=said.is_open or said.tier == _TIER_MAY_NOT_FIT)


class Judge:
    """*touched*: the changed symbols by id."""

    def __init__(
        self,
        adapter: Any,
        touched: Mapping[str, TouchedSymbol],
        repo: Path,
        diff: Diff,
        bases: Bases | None = None,
        sides: Sides | None = None,
        go_types: GoTypes | None = None,
    ) -> None:
        self.adapter = adapter
        self._go_types = go_types if go_types is not None else GoTypes(repo, diff)
        self.bases = bases if bases is not None else Bases(adapter, repo, diff, ())
        self.touched = touched
        self.repo = repo
        self.diff = diff
        self.brought = {f.new_path: f.added_lines for f in diff.files if f.new_path}  # the lines of each file that the diff wrote
        self._sites: dict[str, dict[tuple[int, int], tuple[CallSite, ast.Call]]] = {}
        self._imported: dict[str, dict[str, str]] = {}  # by file: the name that an import gives, and the one that it stands for
        self._sides = sides if sides is not None else Sides(repo, diff)
        self._types: dict[str, Types] = {}  # by the changed function: what was found is the same for each of its callers
        self._classes: set[str] | None = None
        self._modules: dict[str, ast.Module] = {}
        self._declared: dict[str, tuple[Declared | None, Declared | None]] = {}
        self._at: dict[tuple[str, str, str], list[SurePlace]] = {}
        self._type_parts: dict[tuple[str, str], dict[str, Any]] = {}
        self._type_breaks: dict[tuple[str, str], dict[tuple[int, int], str]] = {}
        self._go_arities: dict[str, int | None] = {}
        self._new_variants: dict[str, list[str]] = {}
        self._handed: dict[str, list[tuple[str, tuple[str, int | None, int | None], str]]] = {}  # by a user: see _handed_by
        self._sources: dict[str, bytes] = {}
        self._rows: dict[str, list[bytes]] = {}
        self._trees: dict[tuple[str, bool], Any | None] = {}
        self._stands_in: dict[str, tuple[tuple[str, str | None], str] | None] = {}  # by a symbol of Rust: see _module
        self._unsaid: dict[str, dict[str, bool]] = {}  # by a function: who uses it without naming it, and whether by a request
        self._of_values: set[tuple[str, str]] = set()  # the files that have nothing of a function but a value that is made with it
        self._having: dict[str, set[str]] = {}  # by the name of a member: the types that have one

    def judged(
        self, per_seed: dict[str, dict[str, list[dict[str, Any]]]], own: Mapping[Link, list[SurePlace]]
    ) -> dict[str, dict[str, list[dict[str, Any]]]]:
        """The same rows, those that use it directly each in the tier of its verdict, with ``because``: why, by the changed symbol, and ``unread``
        where it is open. Of a class that lost its constructor alone they are those that build one and have to look. *own*: the places by which a
        link is judged, where not all of them are."""
        used = {target for tiers in per_seed.values() for row in tiers[_TIER_USES_IT] for target in row.get("uses", ())}
        used.update(seed for seed in per_seed if (one := self.touched.get(seed)) is not None and _has_new_type_part(one))
        named = _places_that_name(self.adapter, used, self._type_parts)
        self._at = named | {
            link: [at for at in named[link] if at[:2] in {each[:2] for each in own[link]}] for link in named.keys() & own.keys()
        }
        names = {link[:2] for link, places in self._at.items() if places}
        self._of_values = {link[:2] for link, places in own.items() if places} - names
        out = {}
        for seed, tiers in per_seed.items():
            differs = one.differs if (one := self.touched.get(seed)) is not None else None
            is_built = one is not None and differs is not None and differs.has_no_constructor and not differs.what and not one.only_fields
            others = {tier: [] for tier in tiers} if is_built else tiers
            new: dict[str, list[dict[str, Any]]] = {**others, _TIER_WILL_BREAK: [], _TIER_MAY_NOT_FIT: [], _TIER_USES_IT: []}
            for row in tiers[_TIER_USES_IT]:
                said = self.of(seed, row)
                if parts := self.added_parts_break_at(seed, row):
                    said = Verdict(_TIER_WILL_BREAK, next(iter(parts.values())))
                if "apart" in row and said.tier != _TIER_WILL_BREAK:
                    said = USES_IT  # it takes it over from the other file, and that it still can
                if is_built and said == USES_IT:
                    continue
                if row["kind"] == NodeKind.FILE and row["via"] == EdgeType.REFERENCES:
                    said = said._replace(is_open=False)  # every project hands on its functions where it is set up: told, and no alarm
                new[said.tier].append(
                    row | ({"because": {seed: said.why}} if said.why else {}) | ({"unread": True} if said.is_open else {})
                )
            if one is not None and _has_new_type_part(one):
                # A field-only edit normally leaves all users one tier below direct. A resolved literal gives stronger evidence.
                for tier in (_TIER_LIKELY_AFFECTED, _TIER_MAY_NEED_TESTING):
                    remaining = []
                    for row in new[tier]:
                        if row["depth"] == 1 and (parts := self.added_parts_break_at(seed, row)):
                            new[_TIER_WILL_BREAK].append(
                                row
                                | {
                                    "because": {seed: next(iter(parts.values()))},
                                    "uses": {**row.get("uses", {}), seed: 1.0},
                                }
                            )
                        else:
                            remaining.append(row)
                    new[tier] = remaining
            out[seed] = new
        return out

    def breaks_at(self, seed: str, row: Mapping[str, Any]) -> dict[int, str]:
        """The lines of a user that break, each asked as if it were its only one, and why."""
        out = {line: why for (line, _column), why in self.added_parts_break_at(seed, row).items()}
        for (line, _column, _rule), said in self.breaking_occurrences(seed, row).items():
            out.setdefault(line, said.why)
        return out

    def breaking_occurrences(self, seed: str, row: Mapping[str, Any]) -> dict[tuple[int, int | None, str], Verdict]:
        """Each occurrence of a broken use, by source line, character column and cause."""
        every = self._at
        out: dict[tuple[int, int | None, str], Verdict] = {
            (line, column, "added-type-part"): Verdict(_TIER_WILL_BREAK, why, rule="added-type-part")
            for (line, column), why in self.added_parts_break_at(seed, row).items()
        }
        try:
            for target, sure in row.get("uses", {}).items():
                if target != seed and (other := self.touched.get(target)) is not None and other.differs is not None:
                    continue  # the call of another one that changed as well: that one is asked for it
                for via in EdgeType:
                    for place in every.get((row["id"], target, via), ()):
                        self._at = {(row["id"], target, via): [place]}
                        said = self.of(seed, {**row, "via": via, "uses": {target: sure}})
                        if said.tier == _TIER_WILL_BREAK and place[0] is not None:
                            out.setdefault((place[0], place[1], said.rule), said)
        finally:
            self._at = every
        return out

    def added_parts_break_at(self, seed: str, row: Mapping[str, Any]) -> dict[tuple[int, int], str]:
        """The exact occurrences broken by added parts of the resolved type."""
        key = row["id"], seed
        if key not in self._type_parts:
            return {}
        if key in self._type_breaks:
            return self._type_breaks[key]
        found: dict[tuple[int, int], str] = {}
        self._type_breaks[key] = found
        one = self.touched.get(seed)
        path = row["file_path"]
        if one is None or one.before is None or not _has_new_type_part(one) or not path:
            return found
        if suffix(path) in go.SPEC.extensions:
            found.update(self._broken_go_literals(one, path, self._type_parts[key].get(GO_POSITIONAL_LITERALS, ())))
            return found
        if (tree := self._tree(path)) is None:
            return found
        rows = self._lines(path)
        if one.node.kind == NodeKind.ENUM:
            non_exhaustive = "non_exhaustive" in (one.before.decorators or ())
            added = self._added_variants(one.before, one.node)
            for line, column, catches_all, same_crate, unavailable in self._type_parts[key].get(ENUM_MATCHES, ()):
                variants = [name for name in added if name not in unavailable]
                if catches_all or (non_exhaustive and not same_crate):
                    continue
                match = syntax_at(tree, rows, line, column, "match_expression")
                if not variants or match is None or self._is_new(path, line, match.end_point[0] + 1):
                    continue
                value = match.child_by_field_name("value")
                if value is not None:
                    at = value.start_point
                    value_column = len(rows[at[0]][: at[1]].decode("utf-8", "replace"))
                    names = ", ".join(f"`{name}`" for name in variants)
                    found[at[0] + 1, value_column] = (
                        f"this match does not cover the new {'variant' if len(variants) == 1 else 'variants'} {names}"
                    )
            return found
        added = [field.name for field in one.fields if field.change == "added"]
        for line, column, unavailable in self._type_parts[key].get(STRUCT_LITERALS, ()):
            literal = syntax_at(tree, rows, line, column, "struct_expression")
            if literal is None or self._is_new(path, line, literal.end_point[0] + 1):
                continue
            if missing := missing_rust_fields(literal, [name for name in added if name not in unavailable]):
                names = ", ".join(f"`{name}`" for name in missing)
                found[line, column] = f"this literal leaves out the new {'field' if len(missing) == 1 else 'fields'} {names}"
        return found

    def _added_variants(self, before: Node, now: Node) -> list[str]:
        if now.id not in self._new_variants:
            old, new = self._tree(before.file_path, before=True), self._tree(now.file_path)
            was = rust_variants(old, before.start_line, before.name) if old is not None and before.start_line else None
            has = rust_variants(new, now.start_line, now.name) if new is not None and now.start_line else None
            self._new_variants[now.id] = [name for name in has if name not in was] if has is not None and was is not None else []
        return self._new_variants[now.id]

    def _broken_go_literals(self, one: TouchedSymbol, path: str, places: Iterable[tuple[int, int, int]]) -> dict[tuple[int, int], str]:
        if not places or one.before is None or (tree := self._tree(path)) is None:
            return {}
        seed, before = one.node.id, one.before
        if seed not in self._go_arities:
            old = self._tree(before.file_path, before=True)
            self._go_arities[seed] = go_struct_arity(old, before.start_line, before.name) if old is not None and before.start_line else None
        previous = self._go_arities[seed]
        if previous is None:
            return {}
        rows = self._lines(path)
        found = {}
        for line, column, arity in places:
            if arity <= previous or (body := syntax_at(tree, rows, line, column, "literal_value")) is None:
                continue
            literal = body.parent if body.parent is not None and body.parent.type == "composite_literal" else body
            if self._is_new(path, literal.start_point[0] + 1, literal.end_point[0] + 1):
                continue
            if positional_count(body) == previous:
                count = f"{previous} {'value' if previous == 1 else 'values'}"
                found[line, column] = f"this positional literal gives {count}, and the struct now takes {arity}"
        return found

    def of(self, seed: str, row: Mapping[str, Any]) -> Verdict:
        one = self.touched.get(seed)
        if one is None or one.differs is None:
            return Verdict(_TIER_MAY_NOT_FIT, "what changed in its declaration is not known", True)
        if not one.differs.what:
            return self._of_type(one, row) if one.differs.has_no_constructor else USES_IT
        if row["via"] == EdgeType.REFERENCES and is_unnamed(seed, one.node.name):
            return USES_IT  # nothing else can say it, so this is where it is written, and the diff wrote that
        if row["id"].endswith(f":{NodeKind.CLASS}") and (row["via"] == EdgeType.CALLS or row["id"].rpartition(":")[0] == _type_of(seed)):
            if not self._places(row, EdgeType.CALLS):
                return USES_IT  # a class that calls it nowhere: building one runs the constructor, and who builds one has a row of its own
        if one.differs.is_new:
            return self._of_new(one, row)
        path = row["file_path"] or ""
        if one.node.kind == NodeKind.METHOD and suffix(one.node.file_path) == ".go" and (lacks := self._handed_without(one.node, row)):
            return Verdict(_TIER_WILL_BREAK, f"`{lacks}` is handed over here, and has no such method as is asked for now")
        closed_to = one.differs.closed_to or (MODULE if one.differs.what in ((OUTSIDE,), (WITHIN,)) else "")
        still_sees = not closed_to or self._still_sees(row["id"], path, one.node, closed_to)
        if one.differs.is_only_closed and still_sees:
            return USES_IT
        if one.differs.closed_to and not still_sees:
            if self._without_its_name(one, row) is None:
                return Verdict(_TIER_WILL_BREAK, _in_words(one.differs.what))
            if len(one.differs.what) == 1 and one.differs.what != ("declaration",):
                return USES_IT
        if row["via"] in _INHERITS and one.differs.parameters:
            return self._of_heir(one, row, path)
        if one.node.kind in (NodeKind.CLASS, NodeKind.INTERFACE):
            if (said := self._of_type(one, row)) != USES_IT:
                return said
            # what a base brought, a field, ``len(cart)``, may be used from here or further on
            if one.differs.bases_gone and not self.bases.keeps_all(one):
                return Verdict(_TIER_MAY_NOT_FIT, _in_words(one.differs.what), True)
        if is_python(one.node):
            return self._of_python(one, row)
        if one.differs.what in ((OUTSIDE,), (WITHIN,)) and still_sees != (one.differs.what == (WITHIN,)):
            return USES_IT  # it does not see what changed
        if not {DECLARES, OUTSIDE, WITHIN}.isdisjoint(one.differs.what):
            # An abstract method has no symbol of its own, and who builds a tuple struct gives all its parts: nobody has read what fits
            return Verdict(_TIER_MAY_NOT_FIT, _in_words(one.differs.what), True)
        return self._of_runs(one, row)

    def _still_sees(self, user: str, path: str, node: Node, closed_to: str) -> bool:
        """Whether *user* can use what is closed to the file, the class or the module of *node*. A Rust module and those below it can have their
        files anywhere (``#[path = "price_tests.rs"] mod tests;``), and a program can have the name of the library beside it."""
        if closed_to == MODULE and (mine := self._module(node.id)) is not None and (its := self._module(user)) is not None:
            return mine[0] == its[0] and f"{its[1]}::".startswith(f"{mine[1]}::")
        if closed_to == CLASS and path == node.file_path:
            around, inside = _type_of(node.id), user.rpartition(":")[0]
            if suffix(path) in java.SPEC.extensions:  # all in the outermost class around it (JLS 6.6.1)
                around = around[: len(path) + 1] + around[len(path) + 1 :].partition(".")[0]
            return f"{inside}.".startswith(f"{around}.")
        return path == node.file_path

    def _module(self, symbol: str) -> tuple[tuple[str, str | None], str] | None:
        """The crate and the module of a symbol of Rust."""
        if symbol not in self._stands_in:
            rows = self.adapter.query("SELECT metadata FROM CodeNode WHERE id = :id", {"id": symbol})
            said = next((json.loads(data or "{}") for (data,) in rows), {})
            self._stands_in[symbol] = ((said["crate"], said.get("root")), said["module"]) if "module" in said and "crate" in said else None
        return self._stands_in[symbol]

    def of_another(self, gone: Node, row: Mapping[str, Any]) -> Verdict | None:
        """Who called a method that is gone, where the one of a base class answers now. None where nothing says that it does not fit."""
        moved = {f.old_path: f.new_path for f in self.diff.files if f.old_path and f.new_path}
        of = _type_of(gone.id).removeprefix(gone.file_path)
        now = self.bases.answers(f"{moved.get(gone.file_path, gone.file_path)}{of}:{NodeKind.CLASS}", [gone.name])
        old, new = (Signature.parse(n.parameters) if n is not None else None for n in (gone, now))
        if now is None or not is_python(now) or NodeKind.FIELD in (now.kind, gone.kind):
            return None
        lines = {place[0] for place in row["called_at"]}
        self._call(row["file_path"], [0, 0])  # it reads the calls of the file
        calls = [c for (line, _), c in self._sites[row["file_path"]].items() if line in lines and _called(c[1]) == gone.name]
        one = TouchedSymbol(now, "modified", 0, before=gone)
        said = _worst(self._of_call(one, old, new, row["file_path"], call) for call in calls) if new is not None else _UNREAD
        if said == USES_IT:
            return None
        return _unless_known(said)._replace(why=f"`{_name(now)}` answers now: {said.why}")

    def _of_type(self, one: TouchedSymbol, row: Mapping[str, Any]) -> Verdict:
        """Who builds one whose constructor went, or came from a base that is none of it any more: what builds it now is what the call has to fit."""
        by = self.bases.built(one)
        ids = {one.node.id, *(n.id for n in (by.was, by.now) if n is not None)}
        targets = ids.intersection(row.get("uses", ())) if not by.is_as_before else ()
        places = self._places({**row, "uses": targets}, EdgeType.CALLS)
        return _worst(self._of_building(one, by, row["file_path"], place) for place in places)

    def _of_building(self, one: TouchedSymbol, by: Built, path: str, place: Place) -> Verdict:
        if is_python(one.node):
            return self._of_built(one, by, path, self._call(path, place) if place[1] is not None else None)
        calls = [call for call in self._calls(one, path, [place]) if call is not None]
        tree = self._tree(path)
        named = named_at(tree, self._rows[path], one.node.name, place[0], place[1]) if tree is not None and calls else []
        return self._of_counts(by, path, [call.count for call in calls]) if any(map(names_a_class, named)) else USES_IT

    def _of_built(self, one: TouchedSymbol, by: Built, path: str, call: tuple[CallSite, ast.Call] | None) -> Verdict:
        """Python: whether what builds one takes what the call gives."""
        if call is None:
            return USES_IT
        if by.now is None and not by.is_known:
            gives = call[0].n_positional or call[0].keywords or call[0].star or call[0].dstar
            return Verdict(_TIER_MAY_NOT_FIT, "nobody can read here what builds it now", True) if gives else USES_IT
        none = Node(f"{_type_of(one.node.id)}:{NodeKind.METHOD}", "__init__", NodeKind.METHOD, one.node.file_path, parameters="(self)")
        was, now = by.was or (none if by.was_known else None), by.now or none
        old, new = (Signature.parse(n.parameters) if n is not None else None for n in (was, now))
        said = self._of_call(TouchedSymbol(now, "modified", 0, before=was), old, new, path, call) if new is not None else _UNREAD
        return said if said == USES_IT else _unless_known(said)._replace(why=f"{_builds(by)}: {said.why}")

    def _of_counts(self, by: Built, path: str, counts: list[int]) -> Verdict:
        """The same in TypeScript and JavaScript, by how many arguments the calls give."""
        if by.now is None:
            if not any(counts):
                return USES_IT
            if self._ending(path) not in TS:
                return Verdict(_TIER_MAY_NOT_FIT, f"{_builds(by)}: JavaScript runs it all the same", True)
            return Verdict(_TIER_WILL_BREAK if by.is_known else _TIER_MAY_NOT_FIT, _builds(by), True)
        takes = declared(self.bases.as_written(by.now.file_path), self._tree(by.now.file_path), by.now.name, *_span(by.now))
        if takes is None or all(takes.takes(count) for count in counts):
            return USES_IT
        return Verdict(_TIER_MAY_NOT_FIT, f"{_builds(by)}: it {takes.in_words()}", True)

    def _of_super(self, one: TouchedSymbol, by: Built, begun: Node) -> tuple[Verdict, list[Place]]:
        """A constructor of a class below, by what it gives to the one above, ``super().__init__(1)`` and ``super(1)``, and where it does."""
        path, (first, last) = begun.file_path, _span(begun)
        found: list[tuple[Verdict, Place]] = []
        if is_python(begun):
            if by.now is not None and by.now.name != begun.name:
                by = by._replace(now=None)  # ``super().__init__`` finds none, whatever ``__new__`` takes
            self._call(path, [0, 0])  # it reads the calls of the file
            for (line, column), call in self._sites[path].items():
                if first <= line <= last and _called(call[1]) == begun.name:
                    found.append((self._of_built(one, by, path, call), [line, column]))
        else:
            todo = [tree.root_node] if (tree := self._tree(path)) is not None else []
            while todo:
                node = todo.pop()
                todo += [n for n in node.children if n.start_point[0] < last and n.end_point[0] + 1 >= first]
                of, given = node.child_by_field_name("function"), node.child_by_field_name("arguments")
                if node.type == "call_expression" and of is not None and of.type == "super" and given is not None:
                    gives = [n for n in given.named_children if n.type != "comment"]
                    if not any(n.type == "spread_element" for n in gives):
                        found.append((self._of_counts(by, path, [len(gives)]), [of.start_point[0] + 1, None]))
        said = _worst(verdict for verdict, _ in found)
        return said, [place for verdict, place in found if verdict == said]

    def builders_below(self, seeds: Collection[str]) -> Iterator[tuple[dict[str, Any], str, Verdict]]:
        """Who builds a class below one of *seeds* whose constructor is another now, with the id of that one: ``Big(1)`` runs the one of ``Cart``, and
        so does ``super().__init__(1)`` in one that has its own. Of a class of which only fields changed beside it, who builds that one, too."""
        for one in (self.touched[seed] for seed in seeds if seed in self.touched):
            if one.node.kind != NodeKind.CLASS or one.differs is None or one.differs.is_new or (by := self.bases.built(one)).is_as_before:
                continue
            built, begun = self.bases.below(one)
            if one.only_fields and one.differs.has_no_constructor:  # who uses it is not asked for the class, but for each of the fields
                built = [*built, one.node.id]
            at = places_between(self.adapter, built)
            for user in _batch_query_callers(self.adapter, built):
                places = at.get((user["id"], user["target_id"], EdgeType.CALLS), ()) if user["via"] == EdgeType.CALLS else ()
                said = _worst(self._of_building(one, by, user["file_path"], [line, column]) for line, column, _ in places)
                if said != USES_IT:
                    yield user, one.node.id, said
            for node in begun:
                said, where = self._of_super(one, by, node)
                if said != USES_IT:
                    row = {
                        "id": node.id,
                        "name": node.name,
                        "kind": node.kind.value,
                        "file_path": node.file_path,
                        "start_line": node.start_line,
                    }
                    more = {"confidence": 1.0, "target_id": one.node.id, "via": EdgeType.CALLS.value, "is_test": bool(node.is_test)}
                    yield {**row, **more, "called_at": where}, one.node.id, said

    def _of_heir(self, one: TouchedSymbol, row: Mapping[str, Any], path: str) -> Verdict:
        """A type, or a method of it, that has to be as the changed one is. The names of its parameters are its own."""
        assert one.differs is not None
        if row["id"] not in self.touched and self._ending(path) in _STRICT and not one.differs.is_of_names:
            return Verdict(_TIER_WILL_BREAK, "its parameters changed, and this one has the old ones")
        return Verdict(_TIER_MAY_NOT_FIT, _in_words(one.differs.what))

    def _of_new(self, one: TouchedSymbol, row: Mapping[str, Any]) -> Verdict:
        """Who uses what was not there before had another one: a constructor that a class did not have, a method of its base."""
        assert one.differs is not None
        if one.differs.is_asked:
            return self._of_asked(one, _type_of(one.node.id), row)
        if self._without_its_name(one, row) is not None:
            return USES_IT  # the route, or the value, is there as before, and another function answers
        calls = self._places(row, EdgeType.CALLS)
        if is_python(one.node) and _is_property(one.node):
            return self._of_a_set(one.node, row)
        if calls and is_python(one.node):
            if one.node.kind != NodeKind.CLASS:
                return self._of_python(one, row)
            now = self.bases.built(one)  # who calls a method of it is asked for that one
            maker = self.touched.get(now.now.id) if now.now is not None else None
            if maker is not None and maker.differs is not None and maker.differs.is_new:
                if places_between(self.adapter, {maker.node.id}, one.node.id):
                    return USES_IT  # building one runs a constructor that is new itself, and that has a row of its own for who does
            built = self._places({**row, "uses": {one.node.id}.intersection(row.get("uses", ()))}, EdgeType.CALLS)
            return _worst(self._of_building(one, now._replace(was=None, was_known=False), row["file_path"], place) for place in built)
        ending = self._ending(one.node.file_path)
        if calls and one.node.kind in (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.HOOK) and ending in READ | go.SPEC.extensions:
            if ending == ".go":
                return _worst(self._of_go(one, row["file_path"], place) for place in calls)
            return _worst(said for place in calls for said in self._of_count(one, row["file_path"], place))
        lines = {place[0] for via in EdgeType for place in self._places(row, via)}
        if row["id"] in self.touched or (lines and lines <= self.brought.get(row["file_path"], set())):
            return USES_IT  # the diff wrote what names it, for the new one
        text = self._read(row["file_path"]).split(b"\n") if lines else []
        if lines and not any(one.node.name.encode() in text[line - 1] for line in lines):
            return USES_IT  # it does not say the name: it builds one of the type, hands it on, or has a field that is one now
        return Verdict(_TIER_MAY_NOT_FIT, "it is new, and this used another one before", True)

    def _of_asked(self, one: TouchedSymbol, of: str, row: Mapping[str, Any]) -> Verdict:
        """An interface asks for one method more. Who says that it implements it has to have that, and in Go, where nobody says so, what is handed
        over as one. Who takes one, holds one or calls one is asked for nothing."""
        if self._is_new_type(of):
            return USES_IT
        if row["via"] in _INHERITS:
            if row["id"].endswith(f":{NodeKind.METHOD}") or self._has(row["id"], one.node):
                return USES_IT
            return Verdict(_TIER_MAY_NOT_FIT, "it is new, and nothing here shows that this has it", True)
        if one.node.file_path.endswith(".go") and (lacks := self._lacks(one.node.id, row)):
            return Verdict(_TIER_WILL_BREAK, f"it is new, and what this hands over has no such method: `{'`, `'.join(lacks)}`")
        return USES_IT

    def _handed_without(self, method: Node, row: Mapping[str, Any]) -> str | None:
        """Go: the type that a place of *row* hands over as an interface which asks for *method* in a form that the type does not have. The interface
        or the type can be the one that changed: the build has compared what they are now. One place can hand over several values, each as an
        interface of its own (``return pair()``): what another one of them lacks has nothing to do with *method*."""
        targets = {method.id, *row.get("uses", ())}
        here = {(line, column) for via in (EdgeType.REFERENCES, EdgeType.USES_TYPE) for line, column in self._places(row, via)}
        handed = [each for each in self._handed_by(row["id"]) if each[1][1:] in here]
        as_what = {at for target, at, _lacks in handed if target in targets}
        return next(
            (
                lacks
                for target, at, lacks in handed
                if lacks and at in as_what and target.rsplit(":", 2)[1].rpartition(".")[2] == method.name
            ),
            None,
        )

    def _lacks(self, method: str, row: Mapping[str, Any]) -> list[str]:
        """The types that the places of *row* hand over as an interface with this *method*, and that surely do not have it. Another place of the same
        function can hand over one that has it."""
        here = {(line, column) for line, column in self._places(row, EdgeType.USES_TYPE)}
        return sorted({lacks for target, at, lacks in self._handed_by(row["id"]) if lacks and target == method and at[1:] in here})

    def _handed_by(self, user: str) -> list[tuple[str, tuple[str, int | None, int | None], str]]:
        """What *user* hands over as an interface (``pipeline/languages/go_handover.py``): a method that it depends on by that, as what and where, and the
        type where that surely does not have it."""
        if user not in self._handed:
            self._handed[user] = [
                (target, (call.metadata["via_interface"], line, column), call.metadata.get("lacks", ""))
                for target, metadata in self.adapter.query(
                    f"SELECT b.id, r.metadata FROM {LINKS} WHERE a.id = :id AND r.type IN (:uses, :names) AND instr(r.metadata, '\"via_interface\"') > 0",
                    {"id": user, "uses": EdgeType.USES_TYPE.value, "names": EdgeType.REFERENCES.value},
                )
                for call in each_call(Edge(user, target, EdgeType.USES_TYPE, 1.0, json.loads(metadata)))
                if "via_interface" in call.metadata
                for line, column, _ in sure_places(1.0, places_of(call.metadata))
            ]
        return self._handed[user]

    def _without_its_name(self, one: TouchedSymbol, row: Mapping[str, Any]) -> bool | None:
        """Whether the user sees nothing of the function but what it gives: True where it asks for the route that runs it, ``fetch("/orders")``,
        False where it has a value that is made with it, ``log`` of ``const log = createLogger("a")``. None: it names the function."""
        if (row["id"], one.node.id) in self._of_values:
            return False
        if one.node.id not in self._unsaid:
            into = [(source, json.loads(data or "{}")) for source, _, _, _, data in _stored_into(self.adapter, [one.node.id])]
            self._unsaid[one.node.id] = {
                source: data.get("call_type") == "request"
                for source, data in into
                if data.get("call_type") == "request" or data.get("by_another")
            }
        return self._unsaid[one.node.id].get(row["id"])

    def _is_new_type(self, of: str) -> bool:
        return any(t.differs is not None and t.differs.is_new for id_, t in self.touched.items() if id_.rpartition(":")[0] == of)

    def asked(self) -> dict[str, str]:
        """The methods that an interface asks for now and did not before, each with that interface, where a type says that it implements one."""
        return {
            id_: f"{_type_of(id_)}:{NodeKind.INTERFACE}"
            for id_, one in self.touched.items()
            if one.differs is not None and one.differs.is_asked and self._ending(one.node.file_path) in TS | rust.SPEC.extensions
        }

    def _has(self, id_: str, method: Node) -> bool:
        """Whether a type, or one that it is based on, has a member of the name of *method*. In Rust only what stands in an ``impl`` of a trait
        counts, in whichever file."""
        if method.name not in self._having:
            kinds = {"method": NodeKind.METHOD.value, "field": NodeKind.FIELD.value}
            rows = self.adapter.query(
                "SELECT id FROM CodeNode WHERE name = :name AND kind IN (:method, :field)", {"name": method.name, **kinds}
            )
            self._having[method.name] = {_type_of(each) for (each,) in rows}
        having = self._having[method.name] - {_type_of(method.id)}
        if suffix(method.file_path) in rust.SPEC.extensions:
            name = id_.rsplit(":", 2)[1].rpartition(".")[2]
            return any(f"<{name} as " in each for each in having)
        view, types, level = as_view(self.adapter), {id_}, {id_}
        while level:
            level = {base for _, base in view.bases(sorted(level))} - types
            types |= level
        return not having.isdisjoint(each.rpartition(":")[0] for each in types)

    def _of_runs(self, one: TouchedSymbol, row: Mapping[str, Any]) -> Verdict:
        """Go, TypeScript/JavaScript, Rust, Java: the worst of what its calls come to. Any other language is not read."""
        assert one.differs is not None
        what = one.differs.what if row["via"] in _INHERITS else tuple(w for w in one.differs.what if w not in one.differs.unseen)
        ending = self._ending(one.node.file_path)
        calls, names = self._places(row, EdgeType.CALLS), self._places(row, EdgeType.REFERENCES)
        is_typed = ending in TS and TYPE_PARAMETERS in one.differs.what
        if not what:  # a call that writes its type arguments can have too many or too few
            counted = calls if is_typed else []
            said = [each for place in counted for each in self._of_count(one, row["file_path"], place)]
            return next((each for each in said if each.tier == _TIER_WILL_BREAK), USES_IT)
        if ending in READ and "`get` is new" in what and any(self._calls(one, row["file_path"], calls)):
            return Verdict(_TIER_WILL_BREAK, "it is a property now, and this calls what it gives")
        if ending in READ and "`get` is gone" in what and None in self._calls(one, row["file_path"], [*calls, *names]):
            return Verdict(_TIER_WILL_BREAK, "it is no property any more, and this reads it as one")
        takes_other = one.differs.parameters and not {"parameters", SIGNATURES, one.differs.moved}.isdisjoint(what)
        gives_other = ending == ".go" and "return type" in what  # how many results a place takes stands beside the call
        if row["via"] == EdgeType.RENDERS:
            return Verdict(_TIER_MAY_NOT_FIT, _in_words(what) + ": look at this call", not one.differs.is_of_names)
        if not (takes_other or gives_other or is_typed) or row["via"] not in (*_CALLED, EdgeType.REFERENCES):
            return Verdict(_TIER_MAY_NOT_FIT, _in_words(what))
        if (by_request := self._without_its_name(one, row)) is not None:
            # a framework gives the function its parameters; the request does in Java, and where one says so: ``@Query("n") n: number``
            says = any("@" in (n.parameters or "") for n in (one.before, one.node) if n is not None)
            asks = by_request and (ending in java.SPEC.extensions or says)
            left = what if asks else tuple(part for part in what if part not in ("parameters", one.differs.moved))
            return Verdict(_TIER_MAY_NOT_FIT, _in_words(left), asks and takes_other and not one.differs.is_of_names) if left else USES_IT
        if "through" in row:
            return Verdict(
                _TIER_MAY_NOT_FIT, _in_words(what) + ", and this calls it through an interface", takes_other and not one.differs.is_of_names
            )
        if one.before is None or ending not in READ | go.SPEC.extensions:
            return Verdict(
                _TIER_MAY_NOT_FIT, _in_words(what) + ": look at this call", row["via"] in _CALLED and not one.differs.is_of_names
            )
        names = names if takes_other else []
        if ending == ".go":
            found = [*(self._of_go(one, row["file_path"], place) for place in calls), *(_NAMED for _ in names)]
        else:
            metadata = one.node.metadata or {}
            implicit_args = {"get": 0, "set": 1}.get(metadata.get("accessor", "")) if MEMBER_INSTALLATIONS in metadata else None
            found = [
                *(said for place in calls for said in self._of_count(one, row["file_path"], place, implicit_args=implicit_args)),
                *(said for place in names for said in self._of_count(one, row["file_path"], place)),
            ]
        worst = _worst(found or [Verdict(_TIER_MAY_NOT_FIT, _in_words(what))])
        if (takes_other or gives_other) and not one.differs.is_of_names:
            worst = _unless_known(worst)
        rest = [part for part in what if part not in ("parameters", SIGNATURES, one.differs.moved)]
        is_told = worst.tier == _TIER_WILL_BREAK or ((takes_other or gives_other) and worst.tier != _TIER_USES_IT)
        return Verdict(_TIER_MAY_NOT_FIT, _in_words(rest)) if rest and not is_told else worst

    def _of_count(self, one: TouchedSymbol, path: str, place: Place, *, implicit_args: int | None = None) -> list[Verdict]:
        if one.node.id not in self._declared:
            of = self.bases.as_written
            before, now = one.before, one.node
            self._declared[now.id] = (
                declared(
                    of(before.file_path, before=True),
                    self._tree(before.file_path, before=True),
                    before.name,
                    *_span(before),
                    one.before_function_at,
                )
                if before
                else None,
                declared(of(now.file_path), self._tree(now.file_path), now.name, *_span(now), one.function_at),
            )
        old, new = self._declared[one.node.id]
        if new is None or (old is None and one.before is not None):
            return [Verdict(_TIER_MAY_NOT_FIT, "its parameters changed", True)]
        runs_anyway = not {self._ending(p) for p in (path, one.node.file_path)}.isdisjoint(JS)
        if one.node.id not in self._types:
            had, has = old.function if old is not None else None, new.function
            self._types[one.node.id] = Types(self._sides, (one.before or one.node).file_path, one.node.file_path, had, has, for_a_call=True)
        types = self._types[one.node.id]
        found = []
        calls = (
            self._calls(one, path, [place])
            if implicit_args is None
            else [Given(implicit_args, place[0], place[0], spreads=False, is_unread=False, by_type=False)]
        )
        for call in calls:
            if call is None:
                found.append(_NAMED)
                continue
            is_new = self._is_new(path, call.first, call.last)
            said, why = fits(old, new, call, types, is_new=is_new, runs_anyway=runs_anyway, voids=self._voids)
            found.append(Verdict(_SAID[said], why, rule="broken-call" if said == "refused" else ""))
        return found

    def _calls(self, one: TouchedSymbol, path: str, places: Iterable[Place]) -> list[Given | None]:
        """What stands at these places of the name: a call, or None where it is not called."""
        tree, rows = self._tree(path), self._lines(path)
        return [call for at in places for call in calls_at(tree, rows, one.node.name, at[0], at[1])]

    def uses_nothing(self, path: str, line: int, column: int | None) -> bool:
        """Whether the file uses nothing of what it names there, see :func:`is_no_use`."""
        return self._ending(path) in TS | JS and is_no_use(self._tree(path), self._lines(path), line, column)

    def _lines(self, path: str) -> list[bytes]:
        if path not in self._rows:
            self._rows[path] = self._read(path).split(b"\n")
        return self._rows[path]

    def _ending(self, path: str) -> str:
        return suffix(self.bases.as_written(path))

    def _tree(self, path: str, *, before: bool = False) -> Any | None:
        """A file of the new side, or of the one *before*, as the grammar of its language reads it, once for all that is asked of it. A line that
        it cannot read is no matter of the others: who reads a declaration or a call looks whether that one is whole."""
        if (path, before) not in self._trees:
            written = self.bases.as_written(path, before=before)
            is_read = suffix(written) in READ | go.SPEC.extensions
            source = (self._read_before(path) if before else self._read(path)) if is_read else b""
            self._trees[path, before] = syntax_tree(written, source, in_part=True) if is_read else None
        return self._trees[path, before]

    @cached_property
    def _voids(self) -> set[str]:
        """TypeScript: the names of the types that can be ``void``."""
        rows = self.adapter.query("SELECT name, source FROM CodeNode WHERE kind = :kind", {"kind": NodeKind.TYPE_ALIAS.value})
        return {name for name, source in rows if _CAN_BE_VOID.search(source or "")}

    def _of_go(self, one: TouchedSymbol, path: str, place: Place) -> Verdict:
        """What the review's own judge of Go says, who reads the types, too."""
        change = signature(self._go, one.node) if one.before is None else new_signature(self._go, one.before, one.node)
        if place[1] is None or change is None:
            said = "it is new here" if one.before is None or one.differs is None else _in_words(one.differs.what)
            return Verdict(_TIER_MAY_NOT_FIT, said)
        is_refused = refuses(self._go, change, one.node, path, [place[0], place[1]])
        if is_refused is None:
            what = "it is new" if one.before is None else _in_words(one.differs.what) if one.differs is not None else ""
            return Verdict(_TIER_MAY_NOT_FIT, f"{what}, and the text does not say whether this call fits")
        now = (
            f": it is `{change.written[1]}` now" if change.written[1] else ", as its parameters changed"
        )  # of an interface's nothing is written
        return Verdict(_TIER_WILL_BREAK, f"Go refuses this call{now}", rule="broken-call") if is_refused else USES_IT

    @cached_property
    def _go(self) -> Context:
        """Both sides, for who asks about Go: their files, and the links that call a method through its type."""
        graph = KnowledgeGraph()
        for source, target, via, confidence, metadata in _stored_into(self.adapter, {target for _, target, _ in self._at}):
            if '"through_type"' in metadata:
                path, name, _ = source.rsplit(":", 2)
                graph.add_node(Node(source, name, NodeKind.FUNCTION, path))
                graph.add_edge(Edge(source, target, EdgeType(via), confidence, json.loads(metadata)))
        base, head = self.diff.base, self.diff.head
        before = Snapshot(base, base, _NOWHERE, KnowledgeGraph(), _own_files(self.repo, base), repo=self.repo)
        hidden = hidden_files(self.repo) if head == WORKTREE else frozenset()
        root = self.repo if head == WORKTREE else _NOWHERE
        now = Snapshot(head, head, root, graph, _own_files(self.repo, head), repo=self.repo, hidden=hidden)
        both = Context(before, now, self.diff, Index.of(before), Index.of(now), {}, {}, set(), set(), set(), {}, {}, 0)
        both.go_sides = self._go_types.sides
        return both

    @cached_property
    def _base_attributes(self) -> Attributes:
        return Attributes(self._read_before, lambda: tracked_at(self.repo, self.diff.base))

    @cached_property
    def _head_attributes(self) -> Attributes:
        return Attributes(self._read, lambda: self._open if self.diff.head == WORKTREE else tracked_at(self.repo, self.diff.head))

    def _of_python(self, one: TouchedSymbol, row: Mapping[str, Any]) -> Verdict:
        assert one.differs is not None
        before, rest = one.before, [what for what in one.differs.what if what != "parameters"]
        path = row["file_path"]
        calls = [self._call(path, place) for place in self._places(row, EdgeType.CALLS) if place[1] is not None]
        is_said = any(call is not None and ast.unparse(call[1].func).endswith(".__post_init__") for call in calls)
        if one.node.name == "__post_init__" and not is_said and (one.differs.parameters or one.differs.is_new):
            return self._of_post_init(one.node)
        handed_on = bool(self._places(row, EdgeType.REFERENCES))
        if before is not None and before.decorators != one.node.decorators:
            old_attribute = self._base_attributes.of(before)
            new_attribute = self._head_attributes.of(one.node)
            cannot_call = new_attribute.callable_value is False or (new_attribute.callable_value is None and _is_property(one.node))
            if old_attribute.descriptor is False and new_attribute.descriptor and cannot_call and any(calls):
                return Verdict(_TIER_WILL_BREAK, "it is a property now, and this calls what it gives")
            if old_attribute.descriptor and new_attribute.descriptor is False and (handed_on or None in calls):
                return Verdict(_TIER_WILL_BREAK, "it is no property any more, and this reads it as one")
        if LESS_TO_SET in rest:
            if (said := self._of_a_set(one.node, row)) != USES_IT:
                return said
            rest.remove(LESS_TO_SET)  # who reads it has what it had
        is_bound = before is not None and _way(before) != _way(one.node)
        if one.differs.parameters or one.differs.is_new or is_bound:
            changed = Verdict(_TIER_MAY_NOT_FIT, _in_words(one.differs.what))
            old, new = Signature.parse(before.parameters) if before is not None else None, Signature.parse(one.node.parameters)
            if new is None or (old is None and before is not None):
                return _unless_known(changed)
            by = {decorator_base(d) for n in (one.node, before) if n is not None for d in n.decorators or ()}
            is_plain = by <= SIGNATURE_KEEPING_DECORATORS
            is_given = (
                before is not None and not calls and any(d.rpartition(".")[2] == "fixture" for d in by)
            )  # pytest gives what it asks for
            fits_as_before = is_given or (old is not None and not is_bound and _takes_as_before(old, new))
            by_decorator = Verdict(_TIER_MAY_NOT_FIT, "its parameters changed, and a decorator says how it is called")
            read = calls if "through" not in row else []  # that one may run another method of the name
            found = [by_decorator if call is not None and not is_plain else self._of_call(one, old, new, path, call) for call in read]
            worst = _worst([*found, *([changed] if handed_on or not read else [])])
            if before is None and read and worst == changed and not bind(_seen(new, one.node, False), _GIVES_NOTHING):
                return worst  # who has it handed on can call it with nothing, as before
            if fits_as_before and worst.tier == _TIER_MAY_NOT_FIT:
                worst = USES_IT
            if worst.tier != _TIER_USES_IT or one.differs.is_new:
                gone = {*old.names()} - {*new.names()} if old is not None else set()
                # ``price(**row)``, and ``price(rate=2)`` of a decorated one that has another name for it now
                by_name = any(call is not None and (call[0].dstar or not gone.isdisjoint(call[0].keywords)) for call in read)
                return worst if old is not None and not by_name and _only_other_names(old, new) else _unless_known(worst)
            if one.differs.retyped and (
                one.differs.is_run_otherwise
                or handed_on
                or not is_plain
                or not calls
                or any(call is None or self._gives(one, new, path, call) for call in calls)
            ):
                rest.insert(0, "type of a parameter")
        return Verdict(_TIER_MAY_NOT_FIT, _in_words(rest)) if rest else USES_IT

    def _of_post_init(self, method: Node) -> Verdict:
        """``dataclass`` calls it with the ``InitVar`` fields and nothing else, whatever ``Box(1)`` gives."""
        takes = Signature.parse(method.parameters)
        given = given_to_post_init(self.adapter, self.repo, self.diff, f"{_type_of(method.id)}:{NodeKind.CLASS}", self.bases.head)
        if takes is None or None in given:
            return Verdict(_TIER_MAY_NOT_FIT, "its parameters changed, and what `dataclass` gives it is not known", True)
        refused = [
            bind(takes.drop_first(), CallSite(n, (), star=False, dstar=False, line=0))
            for n in sorted(each for each in given if each is not None)
        ]
        if not any(refused):
            return USES_IT
        why = f"{next(filter(None, refused))[0]}, and `dataclass` gives it the `InitVar` fields alone"
        return (
            Verdict(_TIER_WILL_BREAK, why)
            if all(refused)
            else Verdict(_TIER_MAY_NOT_FIT, f"{why}, which are others in a class below", True)
        )

    def _of_call(
        self, one: TouchedSymbol, old: Signature | None, new: Signature, path: str, found: tuple[CallSite, ast.Call] | None
    ) -> Verdict:
        """Whether a call still gives what the function takes: by an object, or by its class, as it is written there."""
        if found is None:
            return Verdict(_TIER_MAY_NOT_FIT, "its parameters changed")
        site, call = found
        is_new = self._is_new(path, call.lineno, call.end_lineno or call.lineno)
        ordered = self._ways(one, path, call)
        ways = ordered or [False, True]
        was_there = old is not None and one.before is not None
        asked, node = (old, one.before) if was_there and not is_new else (new, one.node)
        assert asked is not None and node is not None
        fitted = [way for way in ways if not bind(_seen(asked, node, way), site)]
        if not fitted and asked is not new:
            return Verdict(_TIER_MAY_NOT_FIT, "its parameters changed, and this call, as it reads, did not fit before")
        if not ordered:
            on_object, on_class = (bind(_seen(new, one.node, way), site) for way in ways)
            if on_object and on_class:
                shared = [problem for problem in on_object if problem in on_class]
                why = (
                    ", and ".join(shared)
                    if shared
                    else (f"{', and '.join(on_object)} when taken from an object, and {', and '.join(on_class)} when taken from the class")
                )
                return Verdict(_TIER_WILL_BREAK, why, rule="broken-call")
            answers = [_bound_call(one, old, new, site, is_new, way) for way in ways]
            if any(answer != USES_IT for answer in answers):
                return Verdict(_TIER_MAY_NOT_FIT, "its parameters changed, and this name may hold a method from the class or an object")
            return USES_IT
        return _bound_call(one, old, new, site, is_new, (fitted or ways)[0])

    def _ways(self, one: TouchedSymbol, path: str, call: ast.Call) -> list[bool]:
        """Whether the method is taken from the class, preferred way first. An empty list means its bindings disagree."""
        if isinstance(call.func, ast.Name) and any(_way(node) == "instance" for node in (one.node, one.before) if node is not None):
            return self._ways_of_a_name(one.node.name, path, call)
        return self._ways_of_an_expression(one.node.name, path, call.func)

    def _ways_of_a_name(self, method: str, path: str, call: ast.Call) -> list[bool]:
        module = self._python_names.module(path)
        found = module.call_at(call) if module is not None else None
        if module is None or found is None or not isinstance(found[0].func, ast.Name):
            return [False]
        choices = [way for value, at in module.values_at(found[0].func) for way in self._ways_of_a_binding(method, module, value, at)]
        if len({way[0] for way in choices}) > 1:
            return []
        return max(choices, key=len, default=[False])

    def _ways_of_a_binding(self, method: str, module: Module, value: ast.AST | None, at: PythonPlace) -> list[list[bool]]:
        if isinstance(value, ast.IfExp):
            return self._ways_of_a_binding(method, module, value.body, at) + self._ways_of_a_binding(method, module, value.orelse, at)
        if not isinstance(value, ast.Attribute) or value.attr != method:
            return [[False]]
        by_class = self._python_names._taken_from(module, value, at, by_an_object=False)
        return [[by_class]] if by_class is not None else [self._ways_of_an_expression(method, module.path, value)]

    def _ways_of_an_expression(self, method: str, path: str, value: ast.AST) -> list[bool]:
        of = value.value if isinstance(value, ast.Attribute) else None
        is_super = isinstance(of, ast.Call) and isinstance(of.func, ast.Name) and of.func.id == "super"
        if isinstance(value, ast.Attribute) and not is_super and (method not in _BUILDS or value.attr == method):
            is_class = self._is_class(path, value.value)
            return [is_class, not is_class]
        return [False]

    def _gives(self, one: TouchedSymbol, new: Signature, path: str, found: tuple[CallSite, ast.Call]) -> bool:
        """Whether a call gives something, or may, to a parameter whose type does not take all that it took."""
        assert one.differs is not None
        site, call = found
        ordered = self._ways(one, path, call)
        ways = [_seen(new, one.node, by_class) for by_class in (ordered or [False, True])]
        fitting = [seen for seen in ways if not bind(seen, site)] or ways
        if ordered:
            fitting = fitting[:1]
        return any(not one.differs.retyped.isdisjoint(filled(seen, site)) for seen in fitting)

    @cached_property
    def _python_names(self) -> _Head:
        return self.bases.head if self.bases.head is not None else head_in_database(self.adapter, self.repo, self.diff)

    def _is_class(self, path: str, value: ast.expr) -> bool:
        """Whether what stands before the dot is a class of the project: by its name, or by the one under which the file imports it."""
        name = ast.unparse(value).rpartition(".")[2]
        if path not in self._imported:
            found = ast.walk(self._python(path))
            self._imported[path] = {a.asname: a.name for n in found if isinstance(n, ast.ImportFrom) for a in n.names if a.asname}
        if self._classes is None:
            rows = self.adapter.query("SELECT DISTINCT name FROM CodeNode WHERE kind = :kind", {"kind": NodeKind.CLASS.value})
            self._classes = {each for (each,) in rows}
        return self._imported[path].get(name, name) in self._classes

    @cached_property
    def _open(self) -> WorkingFiles:
        return working_files(self.repo)

    def _places(self, row: Mapping[str, Any], via: str) -> list[Place]:
        if "apart" in row:
            return []  # it only imports it: what else stands in the file is in the row of another
        kinds = _CALLED if via == EdgeType.CALLS else (via,)
        return [
            [line, column]
            for target in row.get("uses", ())
            for kind in kinds
            for line, column, _ in self._at.get((row["id"], target, kind), ())
        ]

    def _of_a_set(self, prop: Node, row: Mapping[str, Any]) -> Verdict:
        """Whether a place of the user sets or deletes a property that has nothing for that: Python refuses it
        (https://docs.python.org/3/library/functions.html#property). A ``cached_property`` takes it."""
        places = {(line, column) for line, column in self._places(row, EdgeType.CALLS)}
        if _keeps_what_is_set(prop) or not places:
            return USES_IT
        done = {
            type(n.ctx).__name__
            for n in ast.walk(self._python(row["file_path"]))
            if isinstance(n, ast.Attribute) and n.attr == prop.name and self._name_of(row["file_path"], n) in places
        }
        has = {
            d.attr
            for c in ast.walk(self._python(prop.file_path))
            if isinstance(c, ast.ClassDef) and any(isinstance(f, ast.FunctionDef) and f.lineno == prop.start_line for f in c.body)
            for f in c.body
            if isinstance(f, ast.FunctionDef) and f.name == prop.name
            for d in f.decorator_list
            if isinstance(d, ast.Attribute)
        }
        for ctx, part, does in (("Store", "setter", "sets"), ("Del", "deleter", "deletes")):
            if ctx in done and part not in has:
                return Verdict(_TIER_WILL_BREAK, f"it is a property without a {part} now, and this {does} it")
        return USES_IT

    def _python(self, path: str) -> ast.Module:
        if path not in self._modules:
            try:
                self._modules[path] = parse_python(self._read(path))
            except (SyntaxError, ValueError):
                self._modules[path] = ast.Module([], [])
        return self._modules[path]

    def _name_of(self, path: str, node: ast.Attribute) -> tuple[int, int]:
        """Where the name behind the dot begins, in characters, as the links have it."""
        line, end = node.end_lineno or node.lineno, node.end_col_offset or 0
        return line, len(self._read(path).split(b"\n")[line - 1][:end].decode("utf-8", "replace")) - len(node.attr)

    def _call(self, path: str, place: Place) -> tuple[CallSite, ast.Call] | None:
        """The call whose name stands there; None where none is, as the name is only read."""
        if path not in self._sites:
            text = self._read(path).decode("utf-8", "replace")
            index, lines = index_calls(text), text.split("\n")
            places = {index.name_at(call, name): line for line, calls in index.calls.items() for call, name in calls}
            self._sites[path] = {at: found for at, line in places.items() for found in call_sites(index, line, None, lines, at)}
        return self._sites[path].get((place[0], place[1]))

    def _read(self, path: str) -> bytes:
        if path not in self._sources:
            source = read_listed(self.repo, path, self._open) if self.diff.head == WORKTREE else read_blob(self.repo, self.diff.head, path)
            self._sources[path] = source or b""
        return self._sources[path]

    def _read_before(self, path: str) -> bytes:
        return read_blob(self.repo, self.diff.base, path) or b""

    def _is_new(self, path: str, first: int, last: int) -> bool:
        """Whether the diff wrote any of the lines on which a call stands."""
        return not self.brought.get(path, frozenset()).isdisjoint(range(first, last + 1))


def _called(call: ast.Call) -> str:
    return call.func.attr if isinstance(call.func, ast.Attribute) else call.func.id if isinstance(call.func, ast.Name) else ""


def _has_new_type_part(one: TouchedSymbol) -> bool:
    if suffix(one.node.file_path) in go.SPEC.extensions:
        return one.before is not None and one.node.kind in (NodeKind.CLASS, NodeKind.TYPE_ALIAS)
    return (
        one.before is not None
        and one.node.kind in (NodeKind.CLASS, NodeKind.ENUM)
        and suffix(one.node.file_path) in rust.SPEC.extensions
        and (one.node.kind == NodeKind.ENUM or any(field.change == "added" for field in one.fields))
    )


def _builds(by: Built) -> str:
    return f"`{_name(by.now)}` builds it now" if by.now is not None else "it has no constructor any more"


def _name(node: Node) -> str:
    return node.id.rsplit(":", 2)[1]


def _own_files(repo: Path, sha: str) -> list[str]:
    """Without what a Go project keeps of others in ``vendor``: to read that, the whole commit would have to be written to a folder. Of a
    type that comes from there nobody can tell then whether it fits."""
    return [path for path in tracked_at(repo, sha) if not path.startswith("vendor/") and "/vendor/" not in path]


def _type_of(id_: str) -> str:
    """What the id of a type begins with that has the member *id_*: its file and its name."""
    path, name, _ = id_.rsplit(":", 2)
    return f"{path}:{name.rpartition('.')[0]}"


def _span(node: Node) -> tuple[int, int]:
    return node.start_line or 0, node.end_line or node.start_line or 0


def _way(node: Node) -> str:
    """How a Python function gets its first parameter: ``static`` and a plain function get it from the call."""
    bases = {decorator_base(d) for d in node.decorators or ()}
    return "static" if "staticmethod" in bases or node.kind != NodeKind.METHOD else "class" if "classmethod" in bases else "instance"


def _bound_call(one: TouchedSymbol, old: Signature | None, new: Signature, site: CallSite, is_new: bool, by_class: bool) -> Verdict:
    """Check the arguments with one binding of the method's receiver."""
    was = _seen(old, one.before, by_class) if old is not None and one.before is not None else None
    now = _seen(new, one.node, by_class)
    if problems := bind(now, site):
        return Verdict(_TIER_WILL_BREAK, "; ".join(problems), rule="broken-call")
    if site.star or site.dstar:
        return Verdict(_TIER_MAY_NOT_FIT, "its parameters changed, and what this call spreads is not known")
    if was is None or is_new:
        return USES_IT
    for a, b in zip_longest(was.positional[: site.n_positional], now.positional[: site.n_positional]):
        if b is not None and (a is None or a.name != b.name):  # what no parameter took went to ``*args``
            gives = f"for `{a.name}`" if a is not None else "beside its parameters"
            return Verdict(_TIER_MAY_NOT_FIT, f"what this call gives {gives} goes to `{b.name}` now")
    return USES_IT


def _seen(signature: Signature, node: Node, by_class: bool) -> Signature:
    """What a call has to give: ``box.fill(1)`` and ``Box.fill(box, 1)`` are the same call. ``Box(1)`` runs ``__init__`` as an object does."""
    way = _way(node)
    return signature.drop_first() if way == "class" or (way == "instance" and not by_class) else signature


def _takes_as_before(old: Signature, new: Signature) -> bool:
    """Whether Python takes every call that the old one took, and gives each value to the same parameter: what came stands behind all that was there,
    and can be left out. Beside a ``**more`` it takes its name out of that one."""
    if old == new:
        return True
    was, now = ([p for p in one.params if p.kind in ("posonly", "pos")] for one in (old, new))
    if len(now) < len(was) or (old.has_varargs and len(now) > len(was)):
        return False
    if (old.has_varargs and not new.has_varargs) or (old.has_varkw and not new.has_varkw):
        return False
    left = {p.name: p for p in new.params if p not in now[: len(was)]}
    pairs = [*zip(was, now, strict=False), *((p, left.pop(p.name, None)) for p in old.params if p.kind == "kwonly")]
    is_same = all(b is not None and (a.name, a.kind) == (b.name, b.kind) and b.has_default >= a.has_default for a, b in pairs)
    return is_same and all(p.has_default for p in left.values())


def _only_other_names(old: Signature, new: Signature) -> bool:
    """Whether some parameters have a name that no other one had, and nothing else is different: who gives them by their place gives the same."""
    if [(p.kind, p.has_default) for p in old.params] != [(p.kind, p.has_default) for p in new.params]:
        return False
    renamed = {b.name for a, b in zip(old.params, new.params, strict=True) if a.name != b.name}
    return renamed.isdisjoint(p.name for p in old.params)


def _in_words(what: Collection[str]) -> str:
    named = {"parameters", "return type", "receiver", "type parameters", "base classes", "decorators", "declaration", "other signatures"}
    parts = [one for one in what if one in named or one == "type of a parameter"]
    said = [f"its {' and '.join(parts)} changed"] if parts else []
    others = {
        **dict.fromkeys((DECLARES, OUTSIDE, WITHIN), "something that it declares changed"),
    }
    return ", ".join(dict.fromkeys([*said, *(others.get(one, one) for one in what if one not in parts)]))
