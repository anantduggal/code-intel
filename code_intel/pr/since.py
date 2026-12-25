"""What changed since the last report: one line near the top of the sticky pull-request comment.

The comment is edited in place on every push. A reviewer who comes back sees the new report, but not what the push
changed: which findings are new, which the push fixed, what else it touched. Re-reading the whole comment and
comparing it with memory is the work this line saves.

The comment carries its own state for the next run, in a hidden line under the marker: the head it was built at,
short hashes of the changed symbols and of the callers outside the diff, the ids of the findings the comment shows,
and the number of dependents. The next ``code-intel pr --post`` reads that line from the comment it is about to edit
anyway (no extra API call, no cache, no artifact) and compares. ``--previous FILE`` does the same with a saved comment,
for dry runs.

Findings are compared only when both reports ran the graph checks completely (no ``checks.error``, no "not shown"
note). Otherwise a finding that is missing could be cut or crashed rather than fixed, and the line says so instead.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from typing import Any, TypedDict, cast

from code_intel.mcp.formatting import field_label
from code_intel.pr.markdown import _label, _n
from code_intel.pr.review_post import checks_complete

VERSION = 1
MAX_ITEMS = 300  # per list; a longer list is not kept (None), so the comment stays far under GitHub's size limit
_STATE_RE = re.compile(r"<!-- code-intel:state (\{.*?\}) -->")
_SHOWN = ("error", "warning")  # the severities the comment lists; info findings stay in the JSON


class State(TypedDict):
    """What one report leaves for the next. A list is None when it was too long to keep or (findings) incomplete."""

    v: int
    head: str
    changed: list[str] | None  # short hashes of the changed symbols' ids
    values: list[str] | None  # the same of the changed constants and variables; an older code-intel did not keep them
    callers: list[str] | None  # short hashes of the callers outside the diff
    findings: list[str] | None  # ids of the findings the comment shows
    affected: int | None


def _short_hash(symbol_id: str) -> str:
    # 8 hex characters: a collision among MAX_ITEMS ids is about 1 in 100,000, and it can only hide a change
    return hashlib.sha1(symbol_id.encode("utf-8")).hexdigest()[:8]


def _kept(items: list[str]) -> list[str] | None:
    return sorted(set(items)) if len(items) <= MAX_ITEMS else None


def _hashed_ids(rows: list[dict[str, Any]] | None) -> list[str] | None:
    return _kept([_short_hash(row["id"]) for row in rows or [] if row.get("id")])


def _shown_finding_ids(report: dict[str, Any]) -> list[str] | None:
    if not checks_complete(report):
        return None
    return _kept([f["id"] for f in report["findings"] if f.get("severity") in _SHOWN and f.get("id")])


def state_of(report: dict[str, Any], head_sha: str | None) -> State:
    """The part of *report* the next run compares against."""
    return {
        "v": VERSION,
        "head": (head_sha or "")[:12],
        "changed": _hashed_ids(report.get("changed")),
        "values": _kept([_short_hash(field_label(entry)) for entry in _values(report)]),
        "callers": _hashed_ids(report.get("outside_callers")),
        "findings": _shown_finding_ids(report),
        "affected": (report.get("counts") or {}).get("affected"),
    }


def state_comment(report: dict[str, Any], head_sha: str | None) -> str:
    """The hidden line the comment carries. HTML comments are not rendered; ``-->`` cannot occur in the JSON."""
    return f"<!-- code-intel:state {json.dumps(state_of(report, head_sha), separators=(',', ':'), sort_keys=True)} -->"


def read_state(body: str | None) -> State | None:
    """The state an earlier comment carries, or None (no comment, an older code-intel, or a line we cannot read)."""
    m = _STATE_RE.search(body or "")
    if not m:
        return None
    try:
        return _as_state(json.loads(m.group(1)))
    except ValueError:
        return None


# The type each field of this version's state must have. A line of another shape (an older code-intel, a hand edit)
# gives no comparison rather than a wrong one.
_SHAPE: dict[str, tuple[type, ...]] = {
    "head": (str,),
    "changed": (list, type(None)),
    "values": (list, type(None)),
    "callers": (list, type(None)),
    "findings": (list, type(None)),
    "affected": (int, type(None)),
}


def _as_state(obj: object) -> State | None:
    """``obj`` as a State when it has this version's shape, else None."""
    if not isinstance(obj, dict) or obj.get("v") != VERSION:
        return None
    if not all(isinstance(obj.get(k), types) for k, types in _SHAPE.items()):
        return None
    return cast("State", {"v": VERSION, **{k: obj.get(k) for k in _SHAPE}})


# A comparison returns whether it could compare at all, and what moved (empty: nothing). Only the parts that could
# compare may be summed up as "no change".
Said = tuple[bool, list[str]]


def _findings(prev: State, cur: State, report: dict[str, Any]) -> Said:
    before, now = prev.get("findings"), cur["findings"]
    if before is None or now is None:
        checks_ran = "findings" in report or before is not None
        return False, ["findings not compared (the graph checks did not run completely)"] if checks_ran else []
    new, fixed, still = len(set(now) - set(before)), len(set(before) - set(now)), len(set(now) & set(before))
    return True, [f"{_n(new, 'new finding')}, {fixed} fixed, {still} still open"] if new or fixed else []


def _changed(prev: State, cur: State, report: dict[str, Any]) -> Said:
    before, now = prev.get("changed"), cur["changed"]
    if before is None or now is None:
        return False, []
    seen = set(before)
    added = [s for s in report.get("changed") or [] if s.get("id") and _short_hash(s["id"]) not in seen]
    gone = len(seen - set(now))
    return True, _added_phrase(added) + ([f"{gone} no longer changed"] if gone else [])


def _added_phrase(added: list[dict[str, Any]]) -> list[str]:
    if not added:
        return []
    names = ", ".join(f"`{_label(s)}`" for s in added[:3]) + (", …" if len(added) > 3 else "")
    return [f"{_n(len(added), 'more changed symbol')} ({names})"]


def _values(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [entry for entry in report.get("fields") or [] if not entry["class"]]


def _changed_values(prev: State, cur: State, report: dict[str, Any]) -> Said:
    before, now = prev.get("values"), cur["values"]
    if before is None or now is None or not (before or now):
        return False, []
    names = [f"`{entry['name']}`" for entry in _values(report) if _short_hash(field_label(entry)) not in before]
    listed = ", ".join(names[:3]) + (", …" if len(names) > 3 else "")
    gone = len(set(before) - set(now))
    return True, ([f"{_n(len(names), 'more changed value')} ({listed})"] if names else []) + (
        [f"{_n(gone, 'value')} no longer changed"] if gone else []
    )


def _callers(prev: State, cur: State, _report: dict[str, Any]) -> Said:
    before, now = prev.get("callers"), cur["callers"]
    if before is None or now is None:
        return False, []
    more, fewer = len(set(now) - set(before)), len(set(before) - set(now))
    return True, ([f"{_n(more, 'new caller')} outside the diff"] if more else []) + (
        [f"{_n(fewer, 'caller')} outside the diff no longer affected"] if fewer else []
    )


def _dependents(prev: State, cur: State, _report: dict[str, Any]) -> Said:
    before, now = prev.get("affected"), cur["affected"]
    if not isinstance(before, int) or now is None:
        return False, []
    return True, [f"dependents {before} → {now}"] if before != now else []


_COMPARISONS: tuple[tuple[str, Callable[[State, State, dict[str, Any]], Said]], ...] = (
    ("findings", _findings),
    ("changed symbols", _changed),
    ("changed values", _changed_values),
    ("callers", _callers),
    ("dependents", _dependents),
)


def since_line(prev: State | None, report: dict[str, Any], head_sha: str | None) -> str | None:
    """One markdown line: what moved between an earlier report's state *prev* and *report*. None without *prev*."""
    if prev is None:
        return None
    cur = state_of(report, head_sha)
    said = [(what, *compare(prev, cur, report)) for what, compare in _COMPARISONS]
    moved = [phrase for _, _, phrases in said for phrase in phrases]
    compared = [what for what, could, _ in said if could]
    return f"**Since the last report** ({_where(prev, cur)}): " + (" · ".join(moved) if moved else _no_change(compared))


def _where(prev: State, cur: State) -> str:
    head = str(prev.get("head") or "")[:8]
    if not head:
        return "the last run"
    return f"same commit `{head}`" if cur["head"][:8] == head else f"`{head}`"


def _no_change(compared: list[str]) -> str:
    if not compared:
        return "nothing to compare."
    listed = ", ".join(compared[:-1]) + " or " + compared[-1] if len(compared) > 1 else compared[0]
    return f"no change in {listed}."
