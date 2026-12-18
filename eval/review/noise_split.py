"""Where a review's judged comments came from: each judged comment traced back to its review, counted by verdict.

A judge says whether each comment a reviewer posted is a REAL defect or NOT-REAL (noise). To cut the noise, the next
question is which part of code-intel's review made each NOT-REAL comment: the model or a graph check, at what
severity, with or without a code-intel fact behind it, from a unit or the whole-change pass, and what its verify step
said. This reads that from the review JSON itself, model-free::

    python -m eval.review.noise_split --judged judged.jsonl --reviews reviews.json [--near 0] [--out rows.jsonl]

- ``judged.jsonl``: one judged comment per line, ``{"pr", "path", "line", "verdict"}`` plus, when known, ``"text"``
  (the comment's title or first sentence; it breaks ties between two items on one line). ``verdict`` is the judge's
  word (REAL, NOT-REAL, ...), counted as written, upper-cased.
- ``reviews.json``: ``{"<pr>": ["review.json", ...]}``, every ``code-intel review --format json`` output the PR's
  comments were drawn from (two drafts merged: both).

A comment is traced to the item at its place in those reviews (the same file, the same line; ``--near`` widens it): an
``issues`` entry first (what the review posts), then ``pre_existing``, then a graph ``findings`` entry. Its traits:

- ``kind`` (issues | pre_existing | findings: the list it sits in), ``source`` (model | graph | model+graph, or the
  finding's), ``severity``, ``cites_fact`` (any of its evidence names a code-intel fact; a graph finding is one);
- ``rule``: the graph check that fired at that place in that review, if any, whatever the item's source;
- ``unit``: the kind of the review unit that raised it (``stats.units``), or none (the whole-change pass, a graph
  check; also a unit's claim that grounding moved to another line); ``verify``: the outcome of its verify call
  (``stats.units[].verify``, ``stats.unit_review_unplaced_verify``).

It prints counts only: the verdicts, then for each trait each value's verdicts (``-``: none). ``unmatched`` counts,
by verdict, the comments with no item at their place. A comment's item is the one on the nearest line, of the first
kind above, from the first review; or, when the comment's text starts like an item's (or the other way round), that
item. ``ambiguous`` counts the comments with no text to choose by and two first-choice items (the same line and kind,
two reviews) of different sources.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

TRAITS = ("kind", "source", "severity", "cites_fact", "rule", "unit", "verify")
KINDS = ("issues", "pre_existing", "findings")  # the order a place's items are preferred in
TEXT_KEYS = ("what", "title", "message")


def _path(p: Any) -> str:
    return str(p or "").removeprefix("./")


def _line(v: Any) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _norm(text: Any) -> str:
    return " ".join(str(text or "").lower().split())[:60]


def _place_index(rows: Iterable[dict[str, Any]], value: str) -> dict[tuple[str, int | None], str]:
    """``(path, line) -> row[value]`` for the first row at each place."""
    out: dict[tuple[str, int | None], str] = {}
    for r in rows:
        out.setdefault((_path(r.get("path")), _line(r.get("line"))), str(r.get(value) or ""))
    return out


def _unit_index(review: dict[str, Any]) -> tuple[dict[tuple[str, int | None], str], dict[tuple[str, int | None], str]]:
    """Two maps from a place: the kind of the unit that raised an issue there, and its verify outcome."""
    units = [u for u in (review.get("stats") or {}).get("units") or [] if isinstance(u, dict)]
    raised = _place_index(({**i, "kind": u.get("kind") or "unit"} for u in units for i in u.get("issues") or []), "kind")
    unplaced = (review.get("stats") or {}).get("unit_review_unplaced_verify") or []
    verify = _place_index([v for u in units for v in u.get("verify") or []] + list(unplaced), "outcome")
    return raised, verify


def items(review: dict[str, Any], draw: int) -> list[dict[str, Any]]:
    """Every item of one review a comment can come from, with its traits, in the order they are preferred."""
    rules = _place_index((f for f in review.get("findings") or [] if f.get("source", "graph") == "graph"), "rule")
    raised, verify = _unit_index(review)
    out = []
    for kind in KINDS:
        for it in review.get(kind) or []:
            place = (_path(it.get("path")), _line(it.get("line")))
            cites = it.get("evidence") or []
            out.append({
                "kind": kind, "draw": draw, "path": place[0], "line": place[1],
                "text": _norm(next((it[k] for k in TEXT_KEYS if it.get(k)), "")),
                "source": str(it.get("source") or ("graph" if kind == "findings" else "model")),
                "severity": str(it.get("severity") or ""),
                "cites_fact": any(isinstance(c, dict) and c.get("fact") for c in cites) if kind != "findings" else True,
                "rule": rules.get(place, ""), "unit": raised.get(place, ""), "verify": verify.get(place, ""),
            })  # fmt: skip
    return out


def trace(comment: dict[str, Any], pool: Sequence[dict[str, Any]], near: int = 0) -> tuple[dict[str, Any] | None, bool]:
    """The item *comment* came from, and whether that was ambiguous (two sources there, no text to choose by)."""
    path, line = _path(comment.get("path")), _line(comment.get("line"))
    if line is None:
        return None, False
    here = [it for it in pool if it["path"] == path and it["line"] is not None and abs(it["line"] - line) <= near]
    if not here:
        return None, False
    here.sort(key=lambda it: (abs(it["line"] - line), KINDS.index(it["kind"]), it["draw"]))
    text = _norm(comment.get("text"))
    said = [it for it in here if text and it["text"] and (text.startswith(it["text"]) or it["text"].startswith(text))]
    if said:
        return said[0], False
    first = here[0]
    rivals = [it for it in here if it["line"] == first["line"] and it["kind"] == first["kind"]]
    return first, len({it["source"] for it in rivals}) > 1


def split(
    judged: Iterable[dict[str, Any]], reviews: dict[str, list[dict[str, Any]]], near: int = 0
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The counts per trait value and verdict, and one traced row per judged comment."""
    pools = {str(pr): [it for n, r in enumerate(rs, 1) for it in items(r, n)] for pr, rs in reviews.items()}
    by: dict[str, dict[str, Counter[str]]] = {t: defaultdict(Counter) for t in TRAITS}
    verdicts, unmatched, ambiguous, rows = Counter[str](), Counter[str](), 0, []
    for c in judged:
        verdict = str(c.get("verdict") or "").strip().upper() or "NONE"
        found, unsure = trace(c, pools.get(str(c.get("pr")), []), near)
        verdicts[verdict] += 1
        ambiguous += unsure
        if found is None:
            unmatched[verdict] += 1
        else:
            for t in TRAITS:
                by[t][str(found[t]) if found[t] != "" else "-"][verdict] += 1
        rows.append(c | {"traced": found, "ambiguous": unsure})
    counts = {"judged": verdicts.total(), "verdicts": dict(verdicts), "unmatched": dict(unmatched), "ambiguous": ambiguous}
    return counts | {f"by_{t}": {v: dict(n) for v, n in sorted(by[t].items())} for t in TRAITS}, rows


def _jsonl(path: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval.review.noise_split", description="Where a review's judged comments came from, counted by verdict."
    )
    parser.add_argument("--judged", required=True, help="JSON lines: pr, path, line, verdict (and text when known)")
    parser.add_argument("--reviews", required=True, help='JSON: {"<pr>": ["review.json", ...]}')
    parser.add_argument("--near", type=int, default=0, help="trace a comment to an item this many lines away (default 0)")
    parser.add_argument("--out", help="also write one traced row per judged comment (it holds the comments: keep private)")
    args = parser.parse_args(argv)
    paths = json.loads(Path(args.reviews).read_text())
    reviews = {str(pr): [json.loads(Path(p).read_text()) for p in ps] for pr, ps in paths.items()}
    counts, rows = split(_jsonl(args.judged), reviews, args.near)
    if args.out:
        Path(args.out).write_text("".join(json.dumps(r) + "\n" for r in rows))
    print(json.dumps(counts, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
