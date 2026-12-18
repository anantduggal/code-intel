"""Where a review lost each bug it missed: the first stage of the review pipeline that let the bug go, model-free.

A bug a review did not catch was lost at one of four stages, in the order the pipeline runs them. For each gold item
(a known bug: its file, its lines, its side), this tool names the first stage that lost it, from the review's own
records, so "what we are bad at" can be re-run on any practice set or fresh set instead of read once by hand:

- ``NO-REVIEW``: the change has no review to read (no report, or an in-flight placeholder: ``claimed`` with no
  comments, or an ``error``): the user got nothing, and the review's stages do not apply;
- ``CAUGHT``: a comment ranked in the top :data:`TOP` of the final review, within :data:`WINDOW` lines of the bug on
  its file and side, is judged to be the bug (a comment on a range, ``start_line`` to ``line``, is near when any line
  of it is);
- ``GOLD``: the gold item cannot be placed (no file or no line): a gold problem, not the review's;
- ``CONTEXT``: none of what the model was shown held the bug's lines, its function, or a site listed with it (a
  caller, a test): code-intel never put it in front of the model;
- ``SHOWN-IGNORED``: it was shown, but no draft raised anything within the window (``NOT-RAISED`` when what the model
  was shown is unknown: nothing raised, and no telling whether code-intel showed it);
- ``RAISED-LOST``: a draft raised it, and the review lost it after: ``merged`` (no final comment at that place: merged
  into another, demoted or dropped by grounding or a verify call), ``rank>5`` (a final comment in the window, ranked
  past the top), or ``placed>10`` (a comment the judge says is the bug, placed more than the window away);
- ``JUDGE``: a top comment in the window exists, and the judge said it is not the bug;
- ``UNJUDGED``: a top comment in the window has no vote, so CAUGHT and JUDGE cannot be told apart (never counted as a
  miss).

The definitions follow a review benchmark's (a catch is a top-5 comment within 10 lines that the judge says IS the
defect) and the stages of a held-out diagnosis. Each row also keeps every stage's facts (shown by what, raised by
which draft, the final comments in the window with rank and vote), so a reader can re-slice without re-running.

Inputs, one change at a time (or ``--batch``, one change per line)::

    python -m eval.review.miss_stage --gold gold.jsonl --report review.json [--draft d1.json --draft d2.json] \\
        [--manifest manifest.json] [--diff change.diff] [--votes votes.jsonl] --out stages.jsonl

- ``--gold``: JSON lines, one bug each: ``id``, ``path`` (or ``file``), ``start``/``end`` (or ``line``, or
  ``lines: [start, end]``), ``side`` (``LEFT``/``base`` for a line the change removed; else the head), and optionally
  ``function: [start, end]`` (the bug's enclosing function) and ``sites: [[path, start, end], ...]`` (callers, tests).
- ``--report``: the review's JSON. code-intel's (``issues`` ranked, ``facts``, ``findings`` with their evidence,
  ``stats.pre_gate_issues``, ``stats.units``) or a plain arm's (``issues``, ``findings`` or ``comments``, or a bare
  list, ranked in order; an explicit ``rank`` wins).
- ``--draft``: each draft's own JSON (the review's answer is its drafts merged); their claims count as raised.
- ``--manifest``: what code-intel showed, from ``python -m eval.review.reach_shown manifest`` (diff hunks, facts,
  reach blocks), or what a reviewer with tools put in front of itself, from ``python -m eval.review.shown_events``:
  ``shown`` (``[{path, side, start, end, by}]``, ``by`` naming what showed it), ``partial`` (a saved reply was cut,
  so a bug shown nowhere in the record may still have been shown: NOT-RAISED, never CONTEXT) and ``partial_paths``
  (files the record may have shown more of than it places, as a cut read of that file: the same, for a bug whose
  file, or a site listed with it, is one of them; a bug elsewhere can still be proved unshown). A path left absolute
  outside the root the record was read with, ending in such a file, is another tree or this repo under another
  spelling, and the record cannot tell which: it never shows the bug, and it keeps the bug out of CONTEXT too (as a
  span meeting its places, or as a partial path); ``--diff``: the diff
  the model read (both sides of every hunk count as shown). Without either, and with nothing shown in the report,
  ``shown`` is unknown and the CONTEXT stage is skipped (never guessed).
- ``--votes``: JSON lines, one judge vote each: the gold's ``id`` (``gold``), the comment's ``rank`` (or its ``path``
  and ``line``), and the vote (``same``: true/false, or ``vote``/``verdict``: same/yes vs not-same/no).

Output: one JSON line per gold item with ``stage`` and ``reason`` (and the gold's ``kind``, and the change's ``size``:
changed lines and files, from ``--diff``), and the counts per stage and reason, the misses per kind, and the median
size per stage on stdout (``--counts`` writes them to a file).
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from pathlib import Path
from typing import Any

FORMAT = "code-intel.miss-stage/1"
WINDOW = 10  # lines: a comment this close to the bug, on its file and side, is about the place of the bug
TOP = 5  # the final comments a reader sees; a catch is among them
STAGES = ("NO-REVIEW", "CAUGHT", "GOLD", "CONTEXT", "SHOWN-IGNORED", "NOT-RAISED", "RAISED-LOST", "JUDGE", "UNJUDGED")
REASONS = ("merged", "rank>5", "placed>10")
_BASE = {"left", "base", "old", "-"}
_YES = {"same", "yes", "y", "true", "1", "caught", "is"}
_NO = {"not-same", "not same", "no", "n", "false", "0", "different", "not"}
MISSES = ("CONTEXT", "SHOWN-IGNORED", "NOT-RAISED", "RAISED-LOST", "JUDGE")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

Span = tuple[str, str, int, int]  # path, side ("base" or "head"), first line, last line


def _side(value: Any) -> str:
    return "base" if str(value or "").strip().lower() in _BASE else "head"


def _int(value: Any) -> int | None:
    try:
        return int(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


# --- the gold -------------------------------------------------------------------------------------------------------


def gold_of(item: dict[str, Any]) -> dict[str, Any] | None:
    """The gold item as ``{id, path, side, start, end, function, sites}``, or None when it cannot be placed."""
    path = item.get("path") or item.get("file")
    lines = item.get("lines")
    start = _int(lines[0]) if isinstance(lines, list) and lines else _int(item.get("start", item.get("line")))
    end = _int(lines[-1]) if isinstance(lines, list) and lines else _int(item.get("end"))
    if not path or start is None:
        return None
    fn = item.get("function")
    sites = [(str(s[0]), int(s[1]), int(s[2] if len(s) > 2 else s[1])) for s in item.get("sites") or [] if len(s) >= 2]
    return {
        "id": str(item.get("id", item.get("gold", f"{path}:{start}"))),
        "path": str(path),
        "side": _side(item.get("side")),
        "start": start,
        "end": max(start, end or start),
        "function": (int(fn[0]), int(fn[1])) if isinstance(fn, list) and len(fn) == 2 else None,
        "sites": sites,
    }


def _near(gold: dict[str, Any], c: dict[str, Any], window: int) -> bool:
    """Whether comment *c* (one line, or ``start``-``line``) has a line within *window* of the bug, on its file and side."""
    if c["line"] is None or c["path"] != gold["path"] or c["side"] != gold["side"]:
        return False
    lo, hi = sorted((c.get("start") or c["line"], c["line"]))
    return lo <= gold["end"] + window and gold["start"] - window <= hi


def _distance(gold: dict[str, Any], c: dict[str, Any]) -> int:
    lo, hi = sorted((c.get("start") or c["line"] or 0, c["line"] or 0))
    return max(0, lo - gold["end"], gold["start"] - hi)


# --- what the review said ---------------------------------------------------------------------------------------------


def _comment(raw: dict[str, Any], rank: int | None, source: str) -> dict[str, Any]:
    return {
        "path": str(raw.get("path") or raw.get("file") or ""),
        "line": _int(raw.get("line", raw.get("start"))),
        "start": _int(raw.get("start_line")),  # a comment on a range: its first line (GitHub's start_line)
        "side": _side(raw.get("side")),
        "rank": _int(raw.get("rank")) or rank,
        "source": source,
        "what": str(raw.get("what") or raw.get("title") or raw.get("body") or raw.get("message") or "")[:200],
    }


def final_comments(report: Any) -> list[dict[str, Any]]:
    """The review's final comments, ranked: code-intel's ``issues`` (its ranking), or a plain arm's ``issues``,
    ``findings`` or ``comments``, or a bare list, in order (an explicit ``rank`` wins)."""
    if isinstance(report, list):
        rows = report
    else:
        key = next((k for k in ("issues", "comments", "findings") if isinstance(report.get(k), list)), None)  # code-intel's: issues
        rows = report.get(key, []) if key else []
    out = [_comment(r, i, "final") for i, r in enumerate((r for r in rows if isinstance(r, dict)), 1)]
    return sorted(out, key=lambda c: c["rank"] or 0)


def draft_claims(report: Any, drafts: Sequence[Any]) -> list[dict[str, Any]]:
    """Every claim a draft raised: each draft's own comments and records, and the report's records of claims before
    its answer (``stats.pre_gate_issues``, and each unit's raised issues in ``stats.units``)."""
    out: list[dict[str, Any]] = []
    for n, d in enumerate(drafts, 1):
        out += [c | {"source": f"draft{n}"} for c in final_comments(d)]
        out += _records(d, f"draft{n}")
    return out + _records(report, "report")


def _records(report: Any, label: str) -> list[dict[str, Any]]:
    if not isinstance(report, dict):
        return []
    stats = report.get("stats") or {}
    rows = [_comment(r, None, f"{label}:pre-gate") | {"gate": r.get("gate")} for r in stats.get("pre_gate_issues") or []]
    rows += [
        _comment(r, None, f"{label}:pre-existing") | {"gate": "pre-existing"}
        for r in report.get("pre_existing") or []
        if isinstance(r, dict)
    ]
    for unit in stats.get("units") or []:
        rows += [_comment(r, None, f"{label}:unit {unit.get('id', '')}") for r in unit.get("issues") or []]
    return rows


# --- what the model was shown -----------------------------------------------------------------------------------------


def shown_spans(report: Any, manifest: dict[str, Any] | None = None, diff: str | None = None) -> list[tuple[Span, str]]:
    """Each run of lines the model was shown, with what showed it: the diff's hunks (both sides), code-intel's facts,
    its flags and their evidence, the units of a unit review, and a manifest's reach blocks and ``shown`` spans."""
    out: list[tuple[Span, str]] = []
    if diff is not None:
        out += [(s, "diff") for s in diff_spans(diff)]
    if manifest:
        out += [((d["path"], "head", d["start"], d["end"]), "diff") for d in manifest.get("diff") or []]
        out += [((f["path"], "head", f["line"], f["line"]), "fact") for f in manifest.get("facts") or [] if f.get("line")]
        out += [((b["path"], "head", b["start"], b["shown_to"]), "reach") for b in manifest.get("blocks") or [] if b.get("shown")]
        out += [
            ((s["path"], _side(s.get("side")), int(s["start"]), int(s.get("end") or s["start"])), str(s.get("by") or "manifest"))
            for s in manifest.get("shown") or []
        ]
    if isinstance(report, dict):
        out += [((f["path"], "head", f["line"], f["line"]), "fact") for f in report.get("facts") or [] if f.get("path") and f.get("line")]
        for f in report.get("findings") or [] if "issues" in report else []:  # code-intel's flags; a plain arm's findings are its comments
            if f.get("path") and f.get("line"):
                out.append(((f["path"], _side(f.get("side")), f["line"], f["line"]), "flag"))
            out += [
                ((e["path"], _side(e.get("side")), e["line"], e["line"]), "flag")
                for e in f.get("evidence") or []
                if e.get("path") and e.get("line")
            ]
        for unit in (report.get("stats") or {}).get("units") or []:
            span = unit.get("span") or []
            if unit.get("path") and len(span) == 2:
                out.append(((unit["path"], "base" if unit.get("kind") == "removed" else "head", int(span[0]), int(span[1])), "unit"))
    return out


def diff_spans(diff: str) -> list[Span]:
    """The lines each hunk of a unified diff shows, context included, at the base and at the head."""
    out: list[Span] = []
    old = new = None
    for line in diff.splitlines():
        if line.startswith("--- "):
            old = None if line[4:] == "/dev/null" else line[4:].removeprefix("a/")
        elif line.startswith("+++ "):
            new = None if line[4:] == "/dev/null" else line[4:].removeprefix("b/")
        elif m := _HUNK.match(line):
            for path, side, start, count in ((old, "base", m[1], m[2]), (new, "head", m[3], m[4])):
                n = 1 if count is None else int(count)
                if path and n:
                    out.append((path, side, int(start), int(start) + n - 1))
    return out


def _places(gold: dict[str, Any]) -> list[Span]:
    """Where the bug can be shown: its lines and its function, on its side, and each site listed with it."""
    places = [(gold["path"], gold["side"], gold["start"], gold["end"])]
    if gold["function"]:
        places.append((gold["path"], gold["side"], *gold["function"]))
    return places + [(p, "head", a, b) for p, a, b in gold["sites"]]


def _shown_by(gold: dict[str, Any], spans: Sequence[tuple[Span, str]]) -> list[str]:
    """What showed the bug: a span meeting one of its places, on that place's side."""
    places = _places(gold)
    hits = [part for (path, side, a, b), part in spans for p, s, x, y in places if path == p and side == s and a <= y and x <= b]
    return list(dict.fromkeys(hits))


def _outside(path: str, target: str) -> bool:
    """Whether *path* is absolute and ends in the repo path *target* at a folder boundary: a read outside the root the
    record was read with, of another tree (a base checkout) or of this repo under another spelling (a symlinked
    folder, a second mount)."""
    return path.startswith("/") and path.endswith("/" + target)


def _in_doubt(gold: dict[str, Any], spans: Sequence[tuple[Span, str]], partial_paths: Collection[str]) -> bool:
    """Whether the record is unsure of a file the bug can be shown in: the bug's own or a listed site's is in
    *partial_paths* (as the repo names it, or left absolute outside the root), or a span outside the root meets one of
    its places. Such a span never shows the bug: it may be another tree."""
    places = _places(gold)
    files = {p for p, *_ in places}
    return any(p in files or any(_outside(p, f) for f in files) for p in partial_paths) or any(
        side == s and a <= y and x <= b and _outside(path, p) for (path, side, a, b), _ in spans for p, s, x, y in places
    )


# --- the judge --------------------------------------------------------------------------------------------------------


def votes_for(gold_id: str, votes: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The judge's votes on comments for one gold item: ``{rank, path, line, same}``."""
    out = []
    for v in votes:
        if str(v.get("gold", v.get("gold_id", v.get("id")))) != gold_id:
            continue
        raw = v.get("same", v.get("vote", v.get("verdict", v.get("judge"))))
        word = str(raw).strip().lower()
        same = True if raw is True or word in _YES else False if raw is False or word in _NO else None
        out.append({"rank": _int(v.get("rank")), "path": v.get("path"), "line": _int(v.get("line")), "same": same})
    return out


def _vote(c: dict[str, Any], votes: Sequence[dict[str, Any]]) -> bool | None:
    for v in votes:
        if (v["rank"] is not None and v["rank"] == c["rank"]) or (v["rank"] is None and v["path"] == c["path"] and v["line"] == c["line"]):
            return v["same"]
    return None


# --- the stage --------------------------------------------------------------------------------------------------------


def stage_of(
    item: dict[str, Any],
    finals: Sequence[dict[str, Any]],
    drafts: Sequence[dict[str, Any]],
    spans: Sequence[tuple[Span, str]] | None,
    votes: Iterable[dict[str, Any]] = (),
    *,
    window: int = WINDOW,
    top: int = TOP,
    partial: bool = False,
    partial_paths: Collection[str] = (),
) -> dict[str, Any]:
    """One gold item's row: its stage, the reason when RAISED-LOST, and every stage's facts. *spans* None: what the
    model was shown is unknown, so the CONTEXT stage is skipped. *partial*: the record of what was shown was cut, so
    a bug it does not show was not proved unshown: NOT-RAISED with ``shown_partial``, not CONTEXT (a bug it shows
    stays shown). *partial_paths*: the files of which the record may hold less than was shown; the same holds for a
    bug whose file, or a listed site's, is one of them, or that a read outside the root may have shown
    (``partial_scope`` says which applied: ``draw`` or ``path``)."""
    gold = gold_of(item)
    if gold is None:
        return {"id": str(item.get("id", "")), "kind": item.get("kind"), "stage": "GOLD", "reason": "cannot be placed (no file or line)"}
    ballots = votes_for(gold["id"], votes)
    in_window = [c | {"same": _vote(c, ballots)} for c in finals if _near(gold, c, window)]
    top_in = [c for c in in_window if c["rank"] is not None and c["rank"] <= top]
    judged_same = [c | {"same": True} for c in [*finals, *drafts] if _vote(c, ballots) is True]
    raised = [c for c in drafts if _near(gold, c, window)]
    shown = None if spans is None else _shown_by(gold, spans)
    row: dict[str, Any] = {
        "id": gold["id"],
        "kind": item.get("kind"),
        "gold": [gold["path"], gold["side"], gold["start"], gold["end"]],
        "shown": None if shown is None else bool(shown),
        "shown_by": shown,
        "raised_by": sorted({c["source"] for c in raised + in_window}),
        "final_in_window": [{"rank": c["rank"], "line": c["line"], "same": c["same"]} for c in in_window],
        "reason": None,
    }
    if any(c["same"] for c in top_in):
        return row | {"stage": "CAUGHT"}
    if shown is not None and not shown and not raised and not in_window:
        scope = "draw" if partial else "path" if _in_doubt(gold, spans or [], partial_paths) else None
        return row | ({"stage": "NOT-RAISED", "shown_partial": True, "partial_scope": scope} if scope else {"stage": "CONTEXT"})
    if not raised and not in_window and not judged_same:
        return row | {"stage": "NOT-RAISED" if shown is None else "SHOWN-IGNORED"}
    if top_in:
        stage = "UNJUDGED" if any(c["same"] is None for c in top_in) else "JUDGE"
        return row | {"stage": stage}
    if in_window:
        return row | {"stage": "RAISED-LOST", "reason": "rank>5"}
    if judged_same:
        far = min(judged_same, key=lambda c: _distance(gold, c))
        return row | {"stage": "RAISED-LOST", "reason": f"placed>{window}", "placed": [far["path"], far["line"], far["source"]]}
    return row | {"stage": "RAISED-LOST", "reason": "merged", "gates": sorted({str(c.get("gate")) for c in raised if c.get("gate")})}


def counts(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """How many gold items each stage (and each RAISED-LOST reason) holds, and the misses among them.
    ``not_raised_partial``: the NOT-RAISED rows that a whole record would have put in CONTEXT or SHOWN-IGNORED (the
    manifest was ``partial``, or a file the bug can be shown in was in doubt), so a reader sees why CONTEXT is rare
    for reviewers with tools; ``not_raised_partial_path`` the part of them that only such a file's record put there."""
    rows = list(rows)
    by_stage = Counter(r["stage"] for r in rows)
    by_reason = Counter(r["reason"] for r in rows if r["stage"] == "RAISED-LOST")
    by_kind = Counter(str(r.get("kind")) for r in rows if r["stage"] in MISSES and r.get("kind"))
    sizes: dict[str, Any] = {}
    for stage in STAGES:
        sized = [r["size"] for r in rows if r["stage"] == stage and r.get("size")]
        if sized:
            sizes[stage] = {k: statistics.median(s[k] for s in sized) for k in ("lines", "files")} | {"n": len(sized)}
    return {
        "format": FORMAT,
        "golds": len(rows),
        "reviewed": len(rows) - by_stage.get("NO-REVIEW", 0),
        "stages": {s: by_stage.get(s, 0) for s in STAGES},
        "raised_lost": dict(sorted(by_reason.items())),
        "missed": sum(by_stage.get(s, 0) for s in MISSES),
        "not_raised_partial": sum(1 for r in rows if r.get("shown_partial")),  # NOT-RAISED only because the record was cut
        "not_raised_partial_path": sum(1 for r in rows if r.get("partial_scope") == "path"),
        "missed_by_kind": dict(by_kind.most_common()),
        "size_median": sizes,
    }


def reviewed(report: Any) -> bool:
    """Whether *report* is a review a user got: a list of comments, or a dict with a comment list, not an in-flight
    placeholder (``claimed`` with no comments) or an ``error`` with none."""
    if isinstance(report, list):
        return True
    if not isinstance(report, dict) or not any(isinstance(report.get(k), list) for k in ("issues", "comments", "findings")):
        return False
    empty = not any(report.get(k) for k in ("issues", "comments", "findings"))
    return not (empty and (report.get("claimed") is True or report.get("error")))


def diff_size(diff: str) -> dict[str, int]:
    """The change's size: its added and removed lines, and its files."""
    rows = [line for line in diff.splitlines() if line[:1] in ("+", "-") and not line.startswith(("+++ ", "--- "))]
    files = {line for line in diff.splitlines() if line.startswith(("+++ ", "--- "))}
    names = {f[4:].removeprefix("a/").removeprefix("b/") for f in files if f[4:] != "/dev/null"}
    return {"lines": len(rows), "files": len(names)}


def stages(
    golds: Iterable[dict[str, Any]],
    report: Any,
    drafts: Sequence[Any] = (),
    manifest: dict[str, Any] | None = None,
    diff: str | None = None,
    votes: Iterable[dict[str, Any]] = (),
    *,
    window: int = WINDOW,
    top: int = TOP,
) -> list[dict[str, Any]]:
    """Every gold item's row for one change and its review."""
    golds = list(golds)
    size = {"size": diff_size(diff)} if diff is not None else {}
    if not reviewed(report):
        return [{"id": str(g.get("id", "")), "kind": g.get("kind"), "stage": "NO-REVIEW", "reason": None} | size for g in golds]
    finals = final_comments(report)
    claims = draft_claims(report, drafts)
    spans = shown_spans(report, manifest, diff)
    known = bool(spans) or manifest is not None or diff is not None
    partial = bool((manifest or {}).get("partial"))
    partial_paths = frozenset(str(p) for p in (manifest or {}).get("partial_paths") or [])
    votes = list(votes)
    return [
        stage_of(g, finals, claims, spans if known else None, votes, window=window, top=top, partial=partial, partial_paths=partial_paths)
        | size
        for g in golds
    ]


# --- command line -----------------------------------------------------------------------------------------------------


def _json(path: str | None) -> Any:
    return json.loads(Path(path).read_text()) if path else None


def _jsonl(path: str | None) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()] if path else []


def _case(case: dict[str, Any], window: int, top: int) -> list[dict[str, Any]]:
    """One line of ``--batch``: ``case``, ``report``, ``drafts`` (paths), ``manifest``, ``diff``, ``gold`` and
    ``votes`` (lists inline, or paths of JSON lines)."""
    golds = case["gold"] if isinstance(case.get("gold"), list) else _jsonl(case.get("gold"))
    raw_votes = case.get("votes")
    votes: list[dict[str, Any]] = raw_votes if isinstance(raw_votes, list) else _jsonl(raw_votes)
    diff = Path(case["diff"]).read_text() if case.get("diff") else None
    rows = stages(
        golds,
        _json(case["report"]) if case.get("report") and Path(case["report"]).exists() else None,
        [_json(p) for p in case.get("drafts") or []],
        _json(case.get("manifest")),
        diff,
        votes,
        window=window,
        top=top,
    )
    return [r | {"case": case.get("case", case.get("report"))} for r in rows]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m eval.review.miss_stage", description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--gold", help="JSON lines, one gold item each")
    parser.add_argument("--report", help="the review's JSON (code-intel's, or a plain arm's comments)")
    parser.add_argument("--draft", action="append", default=[], help="a draft's JSON (repeat for each draft)")
    parser.add_argument("--manifest", help="python -m eval.review.reach_shown manifest's output")
    parser.add_argument("--diff", help="the diff the model read")
    parser.add_argument("--votes", help="JSON lines, one judge vote each")
    parser.add_argument("--batch", help="JSON lines, one change each, instead of the single-change flags")
    parser.add_argument("--window", type=int, default=WINDOW)
    parser.add_argument("--top", type=int, default=TOP)
    parser.add_argument("--out", required=True, help="the rows, JSON lines")
    parser.add_argument("--counts", help="also write the counts here (they always go to stdout)")
    args = parser.parse_args(argv)
    if args.batch:
        rows = [r for case in _jsonl(args.batch) for r in _case(case, args.window, args.top)]
    elif args.gold and args.report:
        diff = Path(args.diff).read_text() if args.diff else None
        rows = stages(
            _jsonl(args.gold),
            _json(args.report),
            [_json(p) for p in args.draft],
            _json(args.manifest),
            diff,
            _jsonl(args.votes),
            window=args.window,
            top=args.top,
        )
    else:
        parser.error("give --gold and --report, or --batch")
    Path(args.out).write_text("".join(json.dumps(r) + "\n" for r in rows))
    summary = json.dumps(counts(rows), indent=1)
    if args.counts:
        Path(args.counts).write_text(summary + "\n")
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
