"""Where a unit review lost a bug it missed: model-free, from the review's JSON and, for Codex, its event stream.

Unit review splits a change into units (each changed function or method), asks the model about one unit at a time,
grounds what it raises, then asks one verify call per finding. For each gold item a review MISSED, this names the
first stage that lost it, in pipeline order:

- ``not-in-unit``: no unit showed its lines (the unit coverage rows say so);
- ``unit-skipped``: a unit showed them, but the review never asked the model about that unit;
- ``unit-no-bug``: its unit was reviewed and the model raised nothing there;
- ``unit-other-line``: the model raised issues in its unit, none at its lines;
- ``grounding``: an issue at its lines was raised, and grounding dropped every one;
- ``verify``: grounded, then the verify call dropped it ("wrong at this commit");
- ``merged-away``: verified, but not among the final issues (folded into another);
- ``ranked-out``: kept, but below the top ``top`` issues the scorer reads;
- ``kept``: kept in the top at its lines, so the scorer or its judge decided (another defect, other wording).

"At its lines" is the scorer's location rule: same file, within ``near`` lines of the gold's span.

With Codex's events (``CODE_INTEL_CODEX_EVENTS``), ``read`` says whether the model went to the gold's code itself:
``lines`` (a command printed them), ``file`` (it named the file), ``none``.

    python -m eval.review.unit_misswalk --answer draw1.json --coverage coverage.jsonl --gold missed.jsonl \\
        [--events DIR] [--near 10] [--top 5] --out walk.jsonl

Inputs:
- ``--answer``: one draw's review JSON: ``issues`` (final, ranked), ``stats.pre_gate_issues`` (each claim and its
  ``gate``: grounding runs first), ``stats.units`` (a list in review order; per unit its ``id``, ``path``, ``span``,
  ``verdict``, the ``issues`` its call raised, and ``verify``: per grounded finding in its span, ``outcome`` and
  ``kept``) and ``stats.unit_review_unplaced_verify`` (the verify records of findings in no unit's span).
  :func:`unit_records` and :func:`verify_records` are the only readers of that shape.
- ``--coverage``: the unit-coverage rows, one per gold item: ``{"gold_id", "unit", "part", "class", ...}``, the unit
  whose parts show it (diff, body, callers, callees, tests, linked units) or null for none. ``part`` and ``class`` are
  passed through. Rows from the stand-in builder are refused: their unit ids match no unit of the review; so are rows
  built with the other graph setting than the review's (``stats.unit_review.graph``). A gold item
  with no row falls back to the unit whose own span holds it (``unit_from``: ``span``), which misses the parts around
  the body.
- ``--gold``: the gold items this draw missed, one per line: ``{"id", "path", "start", "end"}`` (or ``"line"``).
The output has one row per gold item (``where``, ``unit``, ``read``) and prints the count per stage.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

STAGES = ("not-in-unit", "unit-skipped", "unit-no-bug", "unit-other-line", "grounding", "verify", "merged-away", "ranked-out", "kept")
_SED = re.compile(r"sed\s+-n\s+['\"]?(\d+)\s*,\s*(\d+)\s*p")
_HEAD = re.compile(r"head\s+-n\s*(\d+)")
_WHOLE = re.compile(r"\b(cat|nl)\b")

Span = tuple[str, int, int]


def gold_span(item: dict[str, Any]) -> Span:
    """``(path, start, end)`` of a gold item: ``path`` with ``start``/``end`` or ``line``."""
    start = item.get("start", item.get("line"))
    if not item.get("path") or start is None:
        raise ValueError(f"a gold item needs path and start/end or line: {sorted(item)}")
    return str(item["path"]), int(start), int(item.get("end") or start)


def at(issue: dict[str, Any], span: Span, near: int) -> bool:
    """Whether *issue* is at *span*: the same file, its line within *near* lines of the span."""
    path, a, b = span
    line = issue.get("line")
    where = str(issue.get("path") or "").removeprefix("./").removeprefix("a/").removeprefix("b/")
    return where == path and line is not None and a - near <= int(line) <= b + near


def unit_records(answer: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """``stats.units`` by unit id. Each record: ``verdict``, ``issues`` (``path``, ``line``) and ``verify`` (per
    finding: ``path``, ``line``, ``kept``). A list of records with an ``id`` or a mapping by id."""
    units = (answer.get("stats") or {}).get("units") or {}
    if isinstance(units, dict):
        return {str(k): v for k, v in units.items()}
    return {str(r.get("id")): r for r in units}


def verify_records(answer: dict[str, Any], unit: dict[str, Any]) -> list[dict[str, Any]]:
    """The verify records that can be about a gold in *unit*: its own, and those of findings placed in no unit (one
    raised in a caller or callee the unit showed)."""
    stats = answer.get("stats") or {}
    return [*(unit.get("verify") or []), *(stats.get("unit_review_unplaced_verify") or [])]


def unit_at(units: dict[str, dict[str, Any]], span: Span) -> str | None:
    """The first unit whose own ``path`` and ``span`` hold *span*: the fallback when no coverage row names one."""
    path, a, b = span
    for uid, unit in units.items():
        lo, hi = (unit.get("span") or [0, -1])[:2]
        if unit.get("path") == path and lo <= b and a <= hi:
            return uid
    return None


def first_loss(answer: dict[str, Any], unit: dict[str, Any], span: Span, *, near: int, top: int) -> str:
    """The first stage of :data:`STAGES` after the unit that lost the gold at *span* in this draw."""
    raised = unit.get("issues") or []
    if not any(at(i, span, near) for i in raised):
        return "unit-other-line" if raised else "unit-no-bug"
    gated = [i for i in (answer.get("stats") or {}).get("pre_gate_issues") or [] if at(i, span, near)]
    if gated and not any(i.get("gate") == "kept" for i in gated):
        return "grounding"
    checked = [v for v in verify_records(answer, unit) if at(v, span, near)]
    if checked and not any(v.get("kept") for v in checked):
        return "verify"
    ranks = [n for n, i in enumerate(answer.get("issues") or []) if at(i, span, near)]
    if not ranks:
        return "merged-away"
    return "kept" if min(ranks) < top else "ranked-out"


def _items(node: Any) -> Iterator[dict[str, Any]]:
    """Every dict in a decoded JSON event, depth first."""
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _items(v)
    elif isinstance(node, list):
        for v in node:
            yield from _items(v)


def reads(events: Iterable[str]) -> list[str]:
    """The text of each command the model ran and each tool call it made, from Codex's JSONL event lines."""
    out: list[str] = []
    for line in events:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        for item in _items(event):
            if item.get("type") == "command_execution":
                cmd = item.get("command")
                out.append(" ".join(cmd) if isinstance(cmd, list) else str(cmd or ""))
            elif item.get("type") == "mcp_tool_call":
                out.append(json.dumps(item.get("arguments") or {}))
    return out


def _printed(command: str, span: Span) -> bool:
    """Whether *command* printed lines of *span*'s file that overlap the span: a ``sed -n A,Bp`` range, ``head -n``,
    or the whole file (``cat``/``nl`` with no range)."""
    _path, a, b = span
    ranges = [(int(m[1]), int(m[2])) for m in _SED.finditer(command)] + [(1, int(m[1])) for m in _HEAD.finditer(command)]
    if ranges:
        return any(x <= b and a <= y for x, y in ranges)
    return bool(_WHOLE.search(command))


def names(command: str, path: str) -> bool:
    """Whether *command* names *path*: as a whole path, alone or at the end of a longer one (``/work/src/x.py``),
    never as part of another name (``x.py`` in ``max.py``)."""
    return re.search(rf"(?:^|[\s/'\"=]){re.escape(path)}(?:$|[\s'\":;|)])", command) is not None


def read_level(commands: Sequence[str], span: Span) -> str:
    """``lines`` when a command printed the span, ``file`` when one named its file, else ``none``."""
    mine = [c for c in commands if names(c, span[0])]
    if any(_printed(c, span) for c in mine):
        return "lines"
    return "file" if mine else "none"


def coverage_rows(rows: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The unit-coverage rows by gold id (``gold_id``, or ``id``). A row from the stand-in builder is refused: its unit
    id names no unit of the review, so every gold item would read as a skipped unit."""
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("builder") == "stand-in" or str(row.get("unit") or "").startswith("stand-in:"):
            raise ValueError("coverage rows from the stand-in builder: use the unit dump run, whose ids match the review")
        out[str(row.get("gold_id", row.get("id")))] = row
    return out


def check_graph(answer: dict[str, Any], coverage: dict[str, dict[str, Any]]) -> None:
    """Refuse coverage rows built with the other graph setting than the review's (``stats.unit_review.graph``): unit
    ids match either way, but which unit SHOWS a gold differs (a caller is shown only with the graph), so a gold in a
    caller would silently read as ``not-in-unit``."""
    graph = ((answer.get("stats") or {}).get("unit_review") or {}).get("graph")
    built = {m[1] == "True" for r in coverage.values() if (m := re.search(r"graph=(True|False)", str(r.get("builder"))))}
    if isinstance(graph, bool) and built and built != {graph}:
        raise ValueError(f"coverage rows built with graph={sorted(built)} for a review run with graph={graph}")


def walk(
    answer: dict[str, Any],
    coverage: dict[str, dict[str, Any]],
    gold: Sequence[dict[str, Any]],
    commands: Sequence[str] | None = None,
    *,
    near: int = 10,
    top: int = 5,
) -> list[dict[str, Any]]:
    """Each gold item with ``where`` (its first loss), ``unit`` (``unit_from``: ``coverage`` or ``span``), the coverage
    row's ``part`` and ``class``, and ``read`` (``None`` without an event stream)."""
    check_graph(answer, coverage)
    units = unit_records(answer)
    rows = []
    for item in gold:
        span = gold_span(item)
        cov = coverage.get(str(item.get("id")))
        uid = cov.get("unit") if cov is not None else unit_at(units, span)
        source = "coverage" if cov is not None else "span" if uid is not None else None
        read = read_level(commands, span) if commands is not None else None
        where = _stage(answer, units, uid, span, near=near, top=top)
        part = {"part": cov.get("part"), "class": cov.get("class")} if cov is not None else {"part": None, "class": None}
        rows.append(item | {"where": where, "unit": uid, "unit_from": source, "read": read} | part)
    return rows


def _stage(answer: dict[str, Any], units: dict[str, dict[str, Any]], uid: Any, span: Span, *, near: int, top: int) -> str:
    if uid is None:
        return "not-in-unit"
    unit = units.get(str(uid))
    return "unit-skipped" if unit is None else first_loss(answer, unit, span, near=near, top=top)


def _jsonl(path: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def _event_lines(folder: str) -> list[str]:
    return [line for f in sorted(Path(folder).glob("*.jsonl")) for line in f.read_text().splitlines()]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval.review.unit_misswalk",
        description="Where a unit review lost each bug it missed, model-free.",
    )
    parser.add_argument("--answer", required=True, help="one draw's review JSON")
    parser.add_argument("--coverage", required=True, help="the unit-coverage rows (JSON lines {gold_id, unit, part})")
    parser.add_argument("--gold", required=True, help="JSON lines, the gold items this draw missed")
    parser.add_argument("--events", help="the draw's CODE_INTEL_CODEX_EVENTS folder (Codex arms)")
    parser.add_argument("--near", type=int, default=10, help="the scorer's location window, in lines (default 10)")
    parser.add_argument("--top", type=int, default=5, help="how many issues the scorer reads (default 5)")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    answer = json.loads(Path(args.answer).read_text())
    coverage = coverage_rows(_jsonl(args.coverage))
    commands = reads(_event_lines(args.events)) if args.events else None
    rows = walk(answer, coverage, _jsonl(args.gold), commands, near=args.near, top=args.top)
    Path(args.out).write_text("".join(json.dumps(r) + "\n" for r in rows))
    counts = Counter(r["where"] for r in rows)
    print(json.dumps({stage: counts[stage] for stage in STAGES}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
