"""What a diff changes and what depends on it: the one answer behind ``code-intel diff-impact``, the pull-request comment,
the MCP tool ``diff_impact`` and the explorer's changes overlay."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from code_intel.advanced.graphview import as_view
from code_intel.advanced.trace import OVERRIDE_CONFIDENCE
from code_intel.cli_graph.queries import hub_scores, merge_tiers
from code_intel.constants import INSTALLED_FUNCTION_BODY, EdgeType, NodeKind
from code_intel.graph import SurePlace, each_call, places_of, sure_places
from code_intel.mcp.tools.impact import (
    _TIER_ORDER,
    _TIER_USES_IT,
    _TIER_WILL_BREAK,
    Link,
    _affected_symbol,
    _batch_query_callers,
    _classify_tier,
    _stored_into,
    add_uses,
    batch_bfs_each,
    link_of,
    linked_to,
    name_places,
)
from code_intel.models import Edge
from code_intel.pr.bases import Bases, lost_by_bases
from code_intel.pr.diff import DiffError, touched_in_graph
from code_intel.pr.fields import changed_fields, members_apart
from code_intel.pr.removed import RemovedImpact, removed_impact
from code_intel.pr.verdict import USES_IT, Judge, Verdict
from code_intel.review.linemap import Diff
from code_intel.review.made_constructor import REFUSED, Constructors, changed_constructors
from code_intel.review.removed_uses import _Head, head_in_database, runs_unnamed, unnoticed
from code_intel.review.sources import WORKTREE
from code_intel.review.touched import not_followed, range_diff, touched_symbols
from pipeline.languages import runs_through_its_class
from pipeline.languages.of_file import is_python, suffix
from pipeline.ts_file_walker import _TS_EXTENSIONS


@dataclass
class Change:
    """``changed``: every symbol the diff touches (see ``review.touched``), with its ``callers`` count. ``code``: those
    whose change can reach a dependent, which a docstring or an attribute nobody names cannot."""

    changed: list[dict[str, Any]]
    code: list[dict[str, Any]]
    removed: RemovedImpact
    files: int  # how many the diff touches
    notes: list[str]  # what of the diff the symbols do not show
    fields: list[dict[str, Any]] = field(default_factory=list)  # each changed field, or value of a file, and the places that name it
    alone: set[str] = field(default_factory=set)  # the classes of which only fields changed
    constructors: Constructors | None = None  # those that Python makes from a changed field
    judge: Judge | None = None  # who of the direct users breaks
    from_base: dict[str, str] = field(default_factory=dict)  # a member that a class lost with a base, and the name of that one
    head: str = WORKTREE  # where the diff ends: a commit, or the working tree


@dataclass
class Dependents:
    """``per_seed``: each traversed symbol's own tiers. ``merged``: symbol id -> its best tier, its row (a direct one with the
    places of its calls, ``called_at``) and the ids of the changed or removed symbols it depends on."""

    per_seed: dict[str, dict[str, list[dict[str, Any]]]]
    merged: dict[str, dict[str, Any]]


def read_change(adapter: Any, repo: str, spec: str | None) -> Change:
    """What the diff ``spec`` names in ``repo`` changed and removed, as the graph (built at its new side) has it.
    :class:`DiffError` when ``spec`` does not name the two sides of a diff."""
    root = Path(repo)
    try:
        diff = range_diff(root, spec)
    except ValueError as exc:
        raise DiffError(str(exc)) from exc
    return change_of(adapter, root, diff)


def change_of(adapter: Any, root: Path, diff: Diff, *, with_fields_named: bool = True, read: _Head | None = None) -> Change:
    """The same of a diff that is read already. *with_fields_named*: what ``fields`` says, for which the whole project is searched for the name
    of each changed field. Who judges the dependents alone does without: nothing of it leads to one. *read*: see :func:`head_in_database`."""
    touched = touched_symbols(root, diff)
    go = touched.go
    head = head_in_database(adapter, root, diff, (lambda: go.sides) if go is not None else None, read)
    symbols = members_apart(adapter, touched.symbols)
    changed = touched_in_graph(adapter, symbols)
    callers = hub_scores(adapter, [c["id"] for c in changed])
    for c in changed:
        c["callers"] = callers.get(c["id"], 0)
    unseen = unnoticed(adapter, root, diff, {t.node.id: t.dropped for t in symbols}, head)
    code = [c for c in changed if c["change"] != "text" and c["id"] not in unseen]
    in_graph = {c["id"] for c in changed}
    fields = changed_fields(adapter, root, diff, symbols, in_graph, touched.values, touched.new_values) if with_fields_named else []
    alone = {t.node.id for t in symbols if t.only_fields}
    with_fields = [t.node.id for t in symbols if t.fields and is_python(t.node)]
    made = changed_constructors(adapter, root, diff, with_fields, head) if with_fields else None
    bases = Bases(adapter, root, diff, touched.removed, head)
    lost = lost_by_bases(bases, symbols)
    removed = removed_impact(adapter, str(root), diff, touched.removed, lost, (lambda: go.sides) if go is not None else None, head)
    judge = Judge(adapter, {t.node.id: t for t in symbols}, root, diff, bases, touched.sides, touched.go)
    # The graph has no link from who takes the type of a constant (``typeof LIMIT`` in TypeScript): who is known to read one is not all.
    of_file = [f for f in fields if not f["class"]]
    unread = [f["file_path"] for f in of_file if suffix(f["file_path"]) in _TS_EXTENSIONS or not (f["set_at"] or f["read_at"])]
    notes = [*touched.notes, *not_followed(list(dict.fromkeys([*touched.loose, *unread])))]
    return Change(changed, code, removed, len(diff.files), notes, fields, alone, made, judge, lost.base_of, diff.head)


def dependents(adapter: Any, change: Change, depth: int) -> Dependents:
    """Everything that depends on the changed code or still uses what was removed. A file whose row is ``apart`` has no use of its own of any
    of it, see :class:`_UsesOfFiles`."""
    files = _UsesOfFiles(adapter, change.judge)
    per_seed = batch_bfs_each(adapter, [s["id"] for s in change.code], depth, change.alone, files.without_use)
    _without_installations(adapter, per_seed, {s["id"]: s["file_path"] for s in change.code}, files.own)
    if change.judge is not None:
        per_seed = change.judge.judged(per_seed, files.own)
    merged = merge_tiers(_by_their_use(per_seed))
    unnamed = [seed for seed, t in change.judge.touched.items() if runs_unnamed(t.node)] if change.judge is not None else []
    overriding = _through_base(adapter, [s for s in change.code if s["id"] not in unnamed], files)
    lacking = _without_it(adapter, change.judge, per_seed) if change.judge is not None else []
    may_run = {method: OVERRIDE_CONFIDENCE for row, _ in overriding for method in row["uses"]}
    built = _through_constructors(adapter, change.constructors, per_seed) if change.constructors is not None else []
    for row, seed in (*overriding, *lacking):
        tier = _classify_tier(row["path_confidence"], row["path_confidence"])
        said = change.judge.of(seed, row) if tier == _TIER_USES_IT and change.judge is not None else Verdict(tier)
        tier, why, is_open = said.tier, said.why, said.is_open
        _add_direct(merged, row, {seed}, tier, why)
        merged[row["id"]]["unread"] = merged[row["id"]].get("unread", False) or is_open
        _add_best(per_seed[seed], row, tier)
    for row, seed, why in built:
        _add_direct(merged, row, {seed}, _TIER_WILL_BREAK, why)
        _add_best(per_seed[seed], row, _TIER_WILL_BREAK)
    for user, seed, said in change.judge.builders_below(per_seed.keys()) if change.judge is not None else ():
        if (sure := _classify_tier(user["confidence"], user["confidence"])) != _TIER_USES_IT:
            said = Verdict(sure, "")
        row = _direct_user(user) | ({"called_at": user["called_at"]} if "called_at" in user else {})
        _add_direct(merged, row, {seed}, said.tier, said.why)
        merged[row["id"]]["unread"] = merged[row["id"]].get("unread", False) or said.is_open
        _add_best(per_seed[seed], row, said.tier)
    for user in change.removed.users.values():
        row = {k: v for k, v in user.items() if k not in ("uses", "removed_at")}
        for gone, sure in sorted(user["uses"].items()):
            base = change.from_base.get(gone)
            why = "it is gone" if base is None else "another of its bases answers now"
            if base:
                why = f"it came from `{base}`, which is no base of it any more"
            tier, is_open = _classify_tier(sure, sure), False
            if tier == _TIER_USES_IT:
                tier = _TIER_WILL_BREAK
            elif change.judge is not None and (said := change.judge.of_another(change.removed.nodes[gone], row)) is not None:
                tier, why, is_open = said.tier, said.why, said.is_open  # another definition answers now
            _add_direct(merged, row, {gone}, tier, why)
            merged[row["id"]]["unread"] = merged[row["id"]].get("unread", False) or is_open
    for entry in merged.values():
        entry["sym"] = {k: v for k, v in entry["sym"].items() if k != "because"} | (
            {"because": why} if (why := entry["why"].get(entry["tier"])) else {}
        )
        if entry["uses"]:
            entry["sym"] = {**entry["sym"], "uses": entry["uses"]}
    asked = {s["id"] for s in change.code}
    found = {"direct": [entry["sym"] for entry in merged.values()]}
    name_places(adapter, found, {m: c for m, c in may_run.items() if m not in asked}, files.own)
    if change.judge is not None:
        for entry in merged.values():
            row = entry["sym"]
            if seeds := entry["why"].get(_TIER_WILL_BREAK):
                sites = [change.judge.added_parts_break_at(seed, row) for seed in seeds]
                if all(sites):
                    row["called_at"] = [list(place) for place in sorted({place for broken in sites for place in broken})]
    return Dependents(per_seed, merged)


def _without_installations(
    adapter: Any, per_seed: dict[str, dict[str, list[dict[str, Any]]]], seeds: dict[str, str], own: dict[Link, list[SurePlace]]
) -> None:
    """An installation leads to the code that uses its holder. The holder's row and its locations require an actual use."""
    holders = {
        (row["id"], target)
        for seed in seeds
        for rows in per_seed[seed].values()
        for row in rows
        if row["file_path"] == seeds[seed]
        for target in row.get("uses", ())
    }
    installed: set[tuple[str, str]] = set()
    used: set[tuple[str, str]] = set()
    for source, target, via, confidence, metadata in _stored_into(adapter, {target for _, target in holders}):
        link = source, target
        if link not in holders or via == EdgeType.DEFINES:
            continue
        if via == EdgeType.REFERENCES:
            references = each_call(Edge(source, target, EdgeType.REFERENCES, confidence, json.loads(metadata)))
            named = [ref for ref in references if not ref.metadata.get(INSTALLED_FUNCTION_BODY)]
            if len(named) < len(references):
                key = source, target, via
                places = [place for ref in named for place in sure_places(ref.confidence, places_of(ref.metadata))]
                if key in own:
                    kept = {place[:2] for place in own[key]}
                    places = [place for place in places if place[:2] in kept]
                own[key] = places
                if not places:
                    installed.add(link)
                    continue
        used.add(link)
    only_installs = installed - used
    if only_installs:
        for seed in seeds:
            for tier, rows in per_seed[seed].items():
                per_seed[seed][tier] = [
                    row for row in rows if not row.get("uses") or any((row["id"], target) not in only_installs for target in row["uses"])
                ]


class _UsesOfFiles:
    """What the code of a file that stands outside of every function uses. An import is no use of it, nor is a name that the file only hands to who
    imports it (``export default price``), nor what one of its own symbols says as well (``export const three = price(3)``): that one has a row."""

    def __init__(self, adapter: Any, judge: Judge | None) -> None:
        self._adapter, self._judge = adapter, judge
        #: The links of which not every place says what the file does, each with those that do
        self.own: dict[Link, list[SurePlace]] = {}

    def without_use(self, rows: Iterable[Mapping[str, Any]]) -> dict[Link, bool]:
        """Those links of files that are no use, and whether the file has a row of them, ``apart``: not where it declares what they go to."""
        links = {link_of(row) for row in rows}
        none: dict[Link, bool] = {}
        at: dict[Link, list[SurePlace]] = {}
        for user, target, via, sure, metadata in _stored_into(self._adapter, {target for _, target, _ in links}):
            each = each_call(Edge(user, target, EdgeType(via), sure, json.loads(metadata)))
            uses = [one for one in each if "import_style" not in one.metadata]  # an import is a link of the type IMPORTS or USES_TYPE
            at[user, target, via] = [place for one in uses for place in sure_places(one.confidence, places_of(one.metadata))]
            if len(uses) < len(each):
                self.own[user, target, via] = at[user, target, via]
        theirs: dict[tuple[str, str], set[tuple[int, int | None]]] = defaultdict(set)
        for (user, target, _), places in at.items():
            if not user.endswith(f":{NodeKind.FILE}"):
                theirs[user.partition(":")[0], target].update((line, column) for line, column, _ in places)
        for link in links & at.keys():
            path, target = link[0].partition(":")[0], link[1]
            here = [place for place in at[link] if self._judge is None or not self._judge.uses_nothing(path, *place[:2])]
            left = [place for place in here if place[:2] not in theirs[path, target]]
            if not left:
                none[link] = not target.startswith(f"{path}:")
            elif not target.endswith(f":{NodeKind.CLASS}"):  # who builds one is told with all its calls, see ``batch_bfs_each``
                here = left
            if len(here) < len(at[link]):
                self.own[link] = here
        return none


def _by_their_use(per_seed: dict[str, dict[str, list[dict[str, Any]]]]) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Without what a file only imports, where it uses something else of the change, and that import does not break."""
    rows = [row for tiers in per_seed.values() for found in tiers.values() for row in found]
    using = {row["id"] for row in rows if row["kind"] == NodeKind.FILE and "apart" not in row}
    return {
        seed: {
            tier: [row for row in found if tier == _TIER_WILL_BREAK or "apart" not in row or row["id"] not in using]
            for tier, found in tiers.items()
        }
        for seed, tiers in per_seed.items()
    }


def _add_direct(merged: dict[str, dict[str, Any]], row: dict[str, Any], roots: Collection[str], tier: str, why: str) -> None:
    """Add a direct dependent. One already there keeps its best tier and confidence and becomes direct; a use of a
    removed name says more than any other edge."""
    have = merged.setdefault(row["id"], {"sym": row, "tier": tier, "roots": set(), "uses": {}, "why": {}})
    have["roots"] |= set(roots)
    if why:
        have["why"].setdefault(tier, {}).update(dict.fromkeys(sorted(roots), why))
    add_uses(have["uses"], row.get("uses", {}))
    best = max(row["path_confidence"], have["sym"]["path_confidence"])
    if have["sym"]["depth"] > 1 or "apart" in have["sym"] or row["via"] == "REMOVED":
        have["sym"] = row
    have["sym"] = {**have["sym"], "path_confidence": best}
    have["tier"] = min(have["tier"], tier, key=_TIER_ORDER.index)


def _add_best(tiers: dict[str, list[dict[str, Any]]], row: dict[str, Any], tier: str) -> None:
    """Add a direct dependent to one symbol's tiers, unless it is there already and as sure."""
    have = next((t for t, rows in tiers.items() if any(r["id"] == row["id"] for r in rows)), None)
    if have is not None and _TIER_ORDER.index(have) <= _TIER_ORDER.index(tier):
        return
    if have is not None:
        tiers[have] = [r for r in tiers[have] if r["id"] != row["id"]]
    tiers[tier].append(row)


def _direct_user(row: dict[str, Any]) -> dict[str, Any]:
    return {**_affected_symbol(row, 1, row["confidence"]), "uses": dict([linked_to(row)])}


def _through_constructors(adapter: Any, made: Constructors, seeds: Collection[str]) -> list[tuple[dict[str, Any], str, str]]:
    """What the changed fields of a class break, with its id and why: a call that builds an object of it, or of a class below it, and
    that Python refuses now or that gives a value to another field, and a class below it that Python no longer lets be defined."""
    changed = {seed: classes for seed, classes in made.changed.items() if seed in seeds}
    lost = {seed: made.undefined(seed) - {seed} for seed in changed}
    bases = as_view(adapter).bases(sorted({cid for undefined in lost.values() for cid in undefined}))
    users: dict[str, list[dict[str, Any]]] = {}
    for user in _batch_query_callers(
        adapter, sorted({cid for classes in changed.values() for cid in classes} | {base for _, base in bases})
    ):
        users.setdefault(user["target_id"], []).append(user)
    out = []
    for seed, classes in changed.items():
        for cid in classes:
            for user in users.get(cid, ()):
                line = user["start_line"] if user["kind"] != "File" else None
                if user["via"] == "CALLS" and (why := made.breaks(seed, cid, user["file_path"], line)):
                    out.append((_direct_user(user), seed, why))
        for cid, base in bases:
            if cid in lost[seed]:
                found = (u for u in users.get(base, ()) if u["id"] == cid and u["via"] == "EXTENDS")
                out += [(_direct_user(u), seed, REFUSED) for u in found]
    return out


def _through_base(adapter: Any, seeds: list[dict[str, Any]], files: _UsesOfFiles) -> list[tuple[dict[str, Any], str]]:
    """The code that calls a method a changed one overrides, with the changed one's id: the call may run the override.
    The build adds such an edge only where the receiver's type is declared. Only direct callers: further on, a guess
    would stand on a guess."""
    view = as_view(adapter)
    methods = {s["id"]: s["name"] for s in seeds if s["kind"] == "Method" and not runs_through_its_class(s["file_path"], s["name"])}
    owners = view.defines_into(methods, ["Class"])
    bases: dict[str, set[str]] = {}
    level = {owner for _, owner in owners}
    while level:
        bases.update((cls, set()) for cls in level)
        for cls, base in view.bases(level):
            bases[cls].add(base)
        level = {base for cls in level for base in bases[cls]} - bases.keys()
    of_name: dict[tuple[str, str], list[str]] = {}
    for cls, method, name, _ in view.defines_from(set(bases), ["Method"]):
        of_name.setdefault((cls, name), []).append(method)
    overridden = {
        method: [m for base in _above(owner, bases) for m in of_name.get((base, methods[method]), ())] for method, owner in owners
    }
    callers: dict[str, list[dict[str, Any]]] = {}
    found = _batch_query_callers(adapter, sorted({m for found in overridden.values() for m in found}))
    told = files.without_use(caller for caller in found if caller["kind"] == NodeKind.FILE)
    for caller in found:
        if link_of(caller) not in told:
            callers.setdefault(caller["target_id"], []).append(caller)
    return [
        (
            {
                **_affected_symbol({**caller, "via": "OVERRIDE"}, 1, caller["confidence"] * OVERRIDE_CONFIDENCE),
                "uses": dict([linked_to(caller)]),
            },
            method,
        )
        for method, above in overridden.items()
        for m in above
        for caller in callers.get(m, ())
        if caller["via"] == "CALLS" and caller["id"] != method
    ]


def _without_it(adapter: Any, judge: Judge, seeds: Collection[str]) -> list[tuple[dict[str, Any], str]]:
    """Who says that it implements an interface that asks for one method more now, and does not have that, with the method's id: the method has no
    link to who lacks it."""
    out = []
    for method, owner in judge.asked().items():
        seen, todo = {owner}, [owner] if method in seeds else []
        while todo:
            below = [u for u in _batch_query_callers(adapter, todo) if u["via"] in ("EXTENDS", "IMPLEMENTS") and u["id"] not in seen]
            seen.update(u["id"] for u in below)
            lacking = [u for u in below if judge.of(method, u) != USES_IT]
            todo = [u["id"] for u in lacking if u["kind"] == "Interface"]  # it need not have it, and who implements it has to
            out += [(_direct_user(u), method) for u in lacking if u["id"] not in todo]
    return out


def _above(cls: str, bases: dict[str, set[str]]) -> list[str]:
    """The classes that ``cls`` derives from, however far up."""
    above, todo = {cls}, [cls]
    while todo:
        new = bases[todo.pop()] - above
        above |= new
        todo += new
    return sorted(above - {cls})
