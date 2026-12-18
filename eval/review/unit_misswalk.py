"""Where a unit review lost a bug it missed: model-free, from the review's JSON and, for Codex, its event stream.

Unit review splits a change into units (each changed function or method), asks the model about one unit at a time,
grounds what it raises, then asks one verify call per finding. For each gold item a review MISSED, this names the
first stage that lost it, in pipeline order:

- ``not-in-unit``: no unit showed its lines (the unit coverage rows say so);
- ``unit-skipped``: a unit showed them, but the review never asked the model about that unit;
- ``unit-no-bug``: its unit was reviewed and the model raised nothing there;
- ``unit-other-line``: the model raised issues in its unit, none at its lines;
- ``grounding``: an issue at its lines was raised, and grounding dropped every one (a gate record says so; in the
  no-graph arm, which writes no gate records, its "not on the change (diff only)" note does);
- ``verify``: grounded, then the verify call dropped it ("wrong at this commit");
- ``pre-existing``: kept, but moved to the bugs already there (the verify call said the base had it, or grounding
  graded it so), not among the change's issues;
- ``merged-away``: verified, but not among the final issues nor the bugs already there (folded into another);
- ``ranked-out``: kept, but below the top ``top`` issues the scorer reads;
- ``kept``: kept in the top at its lines, so the scorer or its judge decided (another defect, other wording).

"At its lines" is the scorer's location rule: same file, within ``near`` lines of the gold's span. A bug any unit
raised at its lines was not lost at the unit stage, whichever unit the coverage row names: the walk reads every unit's
issues and verify records (a caller unit may raise a bug in a callee it shows, and a verify record is filed under the
unit whose view ties it closest), and ``raised_by`` lists the units that raised it.

With Codex's events (``CODE_INTEL_CODEX_EVENTS``), ``read`` says whether the model went to the gold's code itself:
``lines`` (a command printed them and the model saw them), ``file`` (it named the file), ``none``. A print counts for
the file its own command segment names (``a && b``, ``a; b``), by the command word of a pipe's first stage (``sed -n
A,Bp``, ``head -n N``, ``cat``/``nl`` for the whole file; ``rg cat x.py`` prints nothing of x.py), through its later
stages (``| cat`` passes what came in, ``| head -n N`` keeps its first N lines, ``| sed -n A,Bp`` its lines A to B).
A segment whose output goes to a file (``> f``, ``>> f``) prints nothing.
With the event's output: a print whose recorded output is empty, or says "No such file" for that path (whatever the
exit code: a pipe's last stage hides it), does not count, nor do lines Codex cut from a long output before the model
saw it (:data:`CODEX_CUT`). An event with no output recorded counts as seen.

    python -m eval.review.unit_misswalk --answer draw1.json --coverage coverage.jsonl --gold missed.jsonl \\
        [--events DIR] [--near 10] [--top 5] --out walk.jsonl

Inputs:
- ``--answer``: one draw's review JSON: ``issues`` (final, ranked), ``stats.pre_gate_issues`` (each claim and its
  ``gate``: grounding runs first), ``stats.units`` (a list in review order; per unit its ``id``, ``path``, ``span``,
  ``verdict``, the ``issues`` its call raised, and ``verify``: per grounded finding in its span, ``outcome`` and
  ``kept``) and ``stats.unit_review_unplaced_verify`` (the verify records of findings in no unit's span).
  :func:`unit_records`, :func:`verify_records` and :func:`raised_by` are the only readers of that shape.
- ``--coverage``: the unit-coverage rows, one per gold item: ``{"gold_id", "unit", "part", "class", ...}``, the unit
  whose parts show it (diff, body, callers, callees, tests, linked units) or null for none. ``part`` and ``class`` are
  passed through. Rows from the stand-in builder are refused: their unit ids match no unit of the review; so are rows
  built with the other graph setting than the review's (``stats.unit_review.graph``). A gold item
  with no row falls back to the unit whose own span holds it (``unit_from``: ``span``), which misses the parts around
  the body.
- ``--gold``: the gold items this draw missed, one per line: ``{"id", "path", "start", "end"}`` (or ``"line"``).
The output has one row per gold item (``where``, ``unit``, ``raised_by``, ``read``) and prints the count per stage.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

STAGES = (
    "not-in-unit",
    "unit-skipped",
    "unit-no-bug",
    "unit-other-line",
    "grounding",
    "verify",
    "pre-existing",
    "merged-away",
    "ranked-out",
    "kept",
)
_SED = re.compile(r"sed\s+-n\s+['\"]?(\d+)\s*,\s*(\d+)\s*p")
_HEAD = re.compile(r"head\s+-n\s*(\d+)")
_NUMBERED = re.compile(r"(?:^|[\s'\"(])(?:nl|cat\s+-\w*n)(?=\s)")  # a print that prefixes each line with its number
_SEGMENTS = re.compile(r"&&|\|\||;|\n")
_SHELL = re.compile(r"^\s*(?:\S*/)?(?:ba|z)?sh\s+-\w*c\s+")  # bash -lc '...', /bin/zsh -lc "..."
_SINKS = ("cat", "nl", "less", "more", "tee")  # a pipe stage that passes what came in through
_STDOUT_TO_FILE = re.compile(r"(?:^|[^\d<>&])[1&]?>>?(?!&)")  # ``> f``, ``f>g``, ``1> f``, ``&> f``; not ``2> f``, ``>&2``
_DIFF_ONLY = re.compile(r"^not on the change \(diff only\): .* \(([^()]+):(\d+)\)$")
#: Codex's cut of a long command output before the model sees it: past MAX lines or bytes, only a head and a tail
#: (each at most half the lines and half the bytes). The policy has changed between Codex versions: an approximation.
CODEX_CUT = {"max_lines": 256, "max_bytes": 10_240}
INF = 10**9
#: The review's fold window (``code_intel.review.llm.NEAR_LINES``): unit_pass._fold passes a claim on to grounding only
#: when no earlier one is within this many lines of it in the same file.
FOLD_LINES = 2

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


def verify_records(answer: dict[str, Any], units: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Every verify record of the draw: each unit's own and those of findings placed in no unit. A record is filed
    under the unit whose view ties its place closest (its diff, then its body, then a neighbour it shows), which
    need not be the unit a coverage row names for a gold there."""
    stats = answer.get("stats") or {}
    own = [v for u in units.values() for v in u.get("verify") or []]
    return [*own, *(stats.get("unit_review_unplaced_verify") or [])]


def raised_by(units: dict[str, dict[str, Any]], span: Span, near: int) -> list[str]:
    """The units whose model call raised an issue at *span* (a caller unit can raise one in a callee it shows)."""
    return [uid for uid, u in units.items() if any(at(i, span, near) for i in u.get("issues") or [])]


def unit_at(units: dict[str, dict[str, Any]], span: Span) -> str | None:
    """The first unit whose own ``path`` and ``span`` hold *span*: the fallback when no coverage row names one."""
    path, a, b = span
    for uid, unit in units.items():
        lo, hi = (unit.get("span") or [0, -1])[:2]
        if unit.get("path") == path and lo <= b and a <= hi:
            return uid
    return None


def _unit_stage(units: dict[str, dict[str, Any]], uid: Any, span: Span, near: int) -> str | None:
    """The unit stage's loss of the gold at *span*, or None when some unit raised it there (whichever unit the
    coverage row names: then the unit stage did not lose it)."""
    if raised_by(units, span, near):
        return None
    if uid is None:
        return "not-in-unit"
    unit = units.get(str(uid))
    if unit is None:
        return "unit-skipped"
    return "unit-other-line" if unit.get("issues") else "unit-no-bug"


def _grounded_away(answer: dict[str, Any], units: dict[str, dict[str, Any]], span: Span, near: int) -> bool:
    """Whether grounding dropped every claim at *span*: its gate records say so, or, with none at *span* (the no-graph
    arm writes none), a "not on the change (diff only)" note at each place a unit raised at *span* does (that arm
    drops claims one by one: a claim it kept there goes on). A place within :data:`FOLD_LINES` of a noted one in the
    same file was folded into it before grounding, so that note is its own."""
    gated = [i for i in (answer.get("stats") or {}).get("pre_gate_issues") or [] if at(i, span, near)]
    if gated:
        return not any(i.get("gate") == "kept" for i in gated)
    noted = [m for note in answer.get("notes") or [] if (m := _DIFF_ONLY.match(str(note)))]
    raised = [i for u in units.values() for i in u.get("issues") or [] if at(i, span, near)]
    places = [(str(m[1]), int(m[2])) for m in noted]
    return bool(raised) and all(any(at(i, (p, n, n), FOLD_LINES) for p, n in places) for i in raised)


def first_loss(answer: dict[str, Any], units: dict[str, dict[str, Any]], uid: Any, span: Span, *, near: int, top: int) -> str:
    """The first stage of :data:`STAGES` that lost the gold at *span* in this draw; *uid*: the unit the coverage row
    (or the span fallback) names for it."""
    stage = _unit_stage(units, uid, span, near)
    if stage is not None:
        return stage
    if _grounded_away(answer, units, span, near):
        return "grounding"
    checked = [v for v in verify_records(answer, units) if at(v, span, near)]
    if checked and not any(v.get("kept") for v in checked):
        return "verify"
    ranks = [n for n, i in enumerate(answer.get("issues") or []) if at(i, span, near)]
    if ranks:
        return "kept" if min(ranks) < top else "ranked-out"
    return "pre-existing" if any(at(i, span, near) for i in answer.get("pre_existing") or []) else "merged-away"


def _items(node: Any) -> Iterator[dict[str, Any]]:
    """Every dict in a decoded JSON event, depth first."""
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _items(v)
    elif isinstance(node, list):
        for v in node:
            yield from _items(v)


@dataclass(frozen=True)
class Ran:
    """One command the model ran, or tool call it made: its text and, for a finished command, what it printed."""

    text: str
    output: str | None = None  # the event's aggregated_output; None when it has none (a tool call, an older stream)
    exit_code: int | None = None


def _ran(item: dict[str, Any]) -> Ran | None:
    if item.get("type") == "command_execution":
        cmd, output, code = item.get("command"), item.get("aggregated_output"), item.get("exit_code")
        text = " ".join(cmd) if isinstance(cmd, list) else str(cmd or "")
        return Ran(text, output if isinstance(output, str) else None, code if isinstance(code, int) else None)
    if item.get("type") == "mcp_tool_call":
        return Ran(json.dumps(item.get("arguments") or {}))
    return None


def reads(events: Iterable[str]) -> list[Ran]:
    """Each command the model ran and each tool call it made, from Codex's JSONL event lines. A started or updated
    item is skipped: the same item's completed event carries its output and exit code."""
    out: list[Ran] = []
    for line in events:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") in ("item.started", "item.updated"):
            continue
        out += [r for item in _items(event) if (r := _ran(item)) is not None]
    return out


def _verb(stage: str) -> str:
    """A pipe stage's command word, past a shell wrapper (``bash -lc '...'``) and any quote or bracket."""
    words = _SHELL.sub("", stage).lstrip(" \t'\"(").split(maxsplit=1)
    return words[0].rsplit("/", 1)[-1] if words else ""


def _cuts(stage: str) -> list[tuple[int, int]]:
    """The lines a ``sed -n A,Bp`` or ``head -n N`` stage keeps of what it reads, 1-based; [] for any other verb."""
    verb = _verb(stage)
    if verb == "sed":
        return [(int(m[1]), int(m[2])) for m in _SED.finditer(stage)]
    return [(1, int(m[1])) for m in _HEAD.finditer(stage)] if verb == "head" else []


def _ranges(stage: str) -> list[tuple[int, int]]:
    """The lines of its file a pipe's first stage prints: ``sed -n A,Bp`` ranges, ``head -n N``, the whole file
    (``cat``/``nl``), or none (a search or a listing is not a print)."""
    return _cuts(stage) or ([(1, INF)] if _verb(stage) in ("cat", "nl") else [])


def _through(stage: str, ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """What a later pipe stage leaves of *ranges*: ``sed -n A,Bp`` lines A to B of what came in, ``head -n N`` the
    first N, a sink all, a filter none known."""
    if cut := _cuts(stage):
        return [(a + x - 1, min(b, a + y - 1)) for a, b in ranges for x, y in cut if a + x - 1 <= b]
    return ranges if _verb(stage) in _SINKS else []


def prints(command: str, path: str) -> list[tuple[int, int]]:
    """The line ranges of *path* that *command* prints: from each segment (``&&``, ``||``, ``;``, a new line) whose
    pipe's first stage names the file, through its later stages."""
    out: list[tuple[int, int]] = []
    for segment in _SEGMENTS.split(command):
        first, *rest = segment.split("|")
        if not names(first, path) or _STDOUT_TO_FILE.search(segment):
            continue  # another file's, or its output went to a file: the model saw none of it
        ranges = _ranges(first)
        for stage in rest:
            ranges = _through(stage, ranges)
        out += ranges
    return out


def _failed(ran: Ran, path: str) -> bool:
    """A print that showed nothing of *path*: its recorded output is empty, or says "No such file" for it, whatever the
    exit code (``nl f | sed -n A,Bp`` exits as sed does)."""
    if ran.output is None:
        return False
    found = re.search(rf"(?:^|[\s/:'\"]){re.escape(path)}: No such file", ran.output)
    return not ran.output.strip() or found is not None


def _kept(lines: Sequence[str], max_lines: int, max_bytes: int) -> int:
    """How many of *lines*, from the first, fit in *max_lines* and *max_bytes*."""
    n = size = 0
    for line in lines[:max_lines]:
        size += len(line.encode())
        if size > max_bytes:
            break
        n += 1
    return n


def shown(output: str) -> set[int]:
    """The 0-based indices of *output*'s lines the model saw after Codex's cut (:data:`CODEX_CUT`)."""
    lines = output.splitlines(keepends=True)
    cap_lines, cap_bytes = CODEX_CUT["max_lines"], CODEX_CUT["max_bytes"]
    if len(lines) <= cap_lines and len(output.encode()) <= cap_bytes:
        return set(range(len(lines)))
    head = _kept(lines, cap_lines // 2, cap_bytes // 2)
    tail = _kept(lines[::-1], cap_lines - cap_lines // 2, cap_bytes - cap_bytes // 2)
    return set(range(head)) | {len(lines) - 1 - i for i in range(tail)}


def saw(ran: Ran, span: Span) -> bool:
    """Whether *ran* put *span*'s lines in front of the model: a print of them that did not fail and, with its output,
    that Codex's cut kept (line numbers read off an ``nl``/``cat -n`` print, else counted from the range's start)."""
    path, a, b = span
    regions = [(x, y) for x, y in prints(ran.text, path) if x <= b and a <= y]
    if not regions or _failed(ran, path):
        return False
    if ran.output is None:
        return True  # no output recorded (an older stream): the print counts as seen
    lines, seen = ran.output.splitlines(), shown(ran.output)
    if len(seen) >= len(lines):
        return True
    if _NUMBERED.search(ran.text):
        numbers = {int(m[1]) for i in seen if (m := re.match(r"\s*(\d+)\s", lines[i]))}
        return any(a <= n <= b for n in numbers)
    return any(n - x in seen for x, y in regions for n in range(max(a, x), min(b, y) + 1))


def names(command: str, path: str) -> bool:
    """Whether *command* names *path*: as a whole path, alone or at the end of a longer one (``/work/src/x.py``),
    never as part of another name (``x.py`` in ``max.py``)."""
    return re.search(rf"(?:^|[\s/'\"=]){re.escape(path)}(?:$|[\s'\":;|)<>&])", command) is not None


def read_level(commands: Sequence[Ran | str], span: Span) -> str:
    """``lines`` when a command put the span in front of the model, ``file`` when one named its file, else ``none``."""
    ran = [c if isinstance(c, Ran) else Ran(c) for c in commands]
    mine = [c for c in ran if names(c.text, span[0])]
    if any(saw(c, span) for c in mine):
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
    commands: Sequence[Ran | str] | None = None,
    *,
    near: int = 10,
    top: int = 5,
) -> list[dict[str, Any]]:
    """Each gold item with ``where`` (its first loss), ``unit`` (``unit_from``: ``coverage`` or ``span``), ``raised_by``
    (the units that raised it), the coverage row's ``part`` and ``class``, and ``read`` (``None`` without events)."""
    check_graph(answer, coverage)
    units = unit_records(answer)
    rows = []
    for item in gold:
        span = gold_span(item)
        cov = coverage.get(str(item.get("id")))
        uid = cov.get("unit") if cov is not None else unit_at(units, span)
        source = "coverage" if cov is not None else "span" if uid is not None else None
        read = read_level(commands, span) if commands is not None else None
        where = first_loss(answer, units, uid, span, near=near, top=top)
        part = {"part": cov.get("part"), "class": cov.get("class")} if cov is not None else {"part": None, "class": None}
        rows.append(
            item | {"where": where, "unit": uid, "unit_from": source, "raised_by": raised_by(units, span, near), "read": read} | part
        )
    return rows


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
