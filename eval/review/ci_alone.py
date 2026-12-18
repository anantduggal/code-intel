"""Code-intel alone as a reviewer: its own graph-check findings, in its own rank, as one reviewer's arm file.

``code-intel review`` reports two kinds of output: the model's issues, and the graph checks' ``findings``. To ask how
much code-intel catches ON ITS OWN, its findings are judged as one more reviewer, by the same judge as every vendor.
Two steps, model-free:

``arm``: the review's graph findings as an arm file, the format the same-defect judge reads for every reviewer
(``{"arm", "error", "findings": [{"path", "line", "severity", "title", "body"}, ...]}``, findings in the reviewer's
own rank)::

    python -m eval.review.ci_alone arm --review R.json [--top 5] --out ci_alone.json

- The order is code-intel's own rank: the review writes ``findings`` ranked (``Report.ranked``: severity,
  confidence, fan-in). ``--top`` keeps the first N (default 5, what the judge reads; 0 keeps all).
- Only graph findings (``source`` graph): a model's own finding is the model's, not code-intel's.
- ``body`` is what a reader of the finding sees: its message, the suggestion, and the evidence lines
  (``path:line``, note), the first three.
- ``error``: the review's ``problems`` (what code-intel could not do, such as a graph that failed), else null.
- ``not_in_graph``: how many changed source files the review's graphs lack. Code-intel alone has no check there, so a
  bug in such a file is out of its reach. The arm stays valid, and the count says why.

``rank``: for each gold item, the rank of code-intel's first finding at its location (counts only)::

    python -m eval.review.ci_alone rank --review R.json --gold gold.jsonl [--near 10] [--out ranks.jsonl]

"At the location" is the judge's window: the same file and side, the finding's line within ``near`` lines of the
gold's span (``start``..``end``, or ``line``; a null ``start`` falls back to ``line``). It ranks over every graph finding
the review's JSON holds, not only the top. It prints the counts (rank 1, 2-5, 6-10, past 10, cut, none).

The review keeps at most ``--max-findings`` ranked findings (``--cap``, 50 by default). A gold with no finding at it
counts as ``none`` only when the review cut nothing. When the review says it cut (``summary.findings_cut``, or its note
"N lower-ranked finding(s) not shown"), or when it holds ``--cap`` or more findings and so may have cut, such a gold
counts as ``cut``: a finding past the cut may sit there, so its rank is unknown.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

ARM = "ci_alone"
EVIDENCE_SHOWN = 3
BUCKETS = ("rank_1", "rank_2_5", "rank_6_10", "rank_past_10", "cut", "none")
CAP = 50  # code-intel review's default --max-findings
_CUT_NOTE = re.compile(r"(\d+) lower-ranked finding\(s\) not shown")


def graph_findings(review: dict[str, Any]) -> list[dict[str, Any]]:
    """The review's graph findings, in code-intel's own rank (the order the review wrote them)."""
    return [f for f in review.get("findings") or [] if f.get("source", "graph") == "graph"]


def body(finding: dict[str, Any]) -> str:
    """What a reader of the finding sees: its message, the suggestion, and its first evidence lines."""
    parts = [str(finding.get("message") or "").strip()]
    if finding.get("suggestion"):
        parts.append(f"Suggestion: {str(finding['suggestion']).strip()}")
    for ev in (finding.get("evidence") or [])[:EVIDENCE_SHOWN]:
        path = ev.get("path") or ""
        where = f"{path}:{ev.get('line')}" if path and ev.get("line") is not None else path
        parts.append(" ".join(x for x in ("Evidence:", where, str(ev.get("note") or "").strip()) if x))
    return "\n".join(p for p in parts if p)


def comment(finding: dict[str, Any]) -> dict[str, Any]:
    """One finding as a reviewer's comment, in the arm file's keys."""
    return {
        "path": finding.get("path"),
        "line": finding.get("line"),
        "severity": finding.get("severity"),
        "title": finding.get("title") or "",
        "body": body(finding),
        "rule": finding.get("rule"),
    }


def arm(review: dict[str, Any], top: int = 5) -> dict[str, Any]:
    """The arm file of code-intel alone for one review: its first *top* graph findings (all with 0)."""
    found = graph_findings(review)
    problems = [str(p) for p in review.get("problems") or []]
    error = "; ".join(problems) if problems else None if "findings" in review else "no findings in the review JSON"
    unseen = len(review.get("not_in_graph") or [])
    return {"arm": ARM, "error": error, "not_in_graph": unseen, "findings": [comment(f) for f in (found[:top] if top else found)]}


def _place(gold: dict[str, Any]) -> tuple[str, int, int] | None:
    """The gold's file and span: ``start``..``end``, or ``line`` when ``start`` is missing or null."""
    start = gold.get("start") if gold.get("start") is not None else gold.get("line")
    if start is None:
        return None
    end = gold.get("end")
    return str(gold.get("path") or "").removeprefix("./"), int(start), int(end if end is not None else start)


def _side(row: dict[str, Any]) -> str:
    """LEFT for a base line, else RIGHT (a head line): the two sides' line numbers are not comparable."""
    return "LEFT" if str(row.get("side") or "RIGHT").upper() in ("LEFT", "BASE") else "RIGHT"


def at(finding: dict[str, Any], gold: dict[str, Any], near: int) -> bool:
    """Whether *finding* is at *gold*: the same file and side, its line within *near* lines of the gold's span."""
    place = _place(gold)
    line = finding.get("line")
    if place is None or line is None or _side(finding) != _side(gold):
        return False
    path, start, end = place
    return str(finding.get("path") or "").removeprefix("./") == path and start - near <= int(line) <= end + near


def first_rank(review: dict[str, Any], gold: dict[str, Any], near: int = 10) -> int | None:
    """The 1-based rank of code-intel's first graph finding at *gold*, over all of them; None when none is."""
    return next((n for n, f in enumerate(graph_findings(review), 1) if at(f, gold, near)), None)


def cut(review: dict[str, Any], cap: int = CAP) -> int | None:
    """How many ranked findings the review cut at ``--max-findings``: the count it records (``summary.findings_cut``,
    or its note), else 0 when it holds fewer than *cap* findings (it cut nothing), else None (it may have cut)."""
    said = (review.get("summary") or {}).get("findings_cut")
    if isinstance(said, int):
        return said
    noted = [int(m.group(1)) for note in review.get("notes") or [] if (m := _CUT_NOTE.search(str(note)))]
    if noted:
        return noted[0]
    return 0 if len(review.get("findings") or []) < cap else None


def bucket(rank: int | None, cut: int | None = 0) -> str:
    """The rank's bucket. No finding at the gold is ``none`` only when the review cut nothing, else ``cut``."""
    if rank is None:
        return "none" if cut == 0 else "cut"
    return "rank_1" if rank == 1 else "rank_2_5" if rank <= 5 else "rank_6_10" if rank <= 10 else "rank_past_10"


def counts(ranks: Sequence[int | None], cut: int | None = 0) -> dict[str, int]:
    """How many gold items code-intel's first finding at them reached at each rank, and in the judge's top 5. *cut*:
    the review's (:func:`cut`)."""
    c = Counter(bucket(r, cut) for r in ranks)
    return {"golds": len(ranks), **{b: c[b] for b in BUCKETS}, "top5": c["rank_1"] + c["rank_2_5"]}


def _top(text: str) -> int:
    n = int(text)
    if n < 0:
        raise argparse.ArgumentTypeError("--top is 0 (all) or more")
    return n


def _jsonl(path: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m eval.review.ci_alone", description="Code-intel alone as a reviewer.")
    sub = parser.add_subparsers(dest="step", required=True)
    a = sub.add_parser("arm", help="the review's graph findings as an arm file")
    a.add_argument("--review", required=True, help="code-intel review's JSON")
    a.add_argument("--top", type=_top, default=5, help="keep the first N findings (default 5; 0 keeps all)")
    a.add_argument("--out", required=True)
    r = sub.add_parser("rank", help="the rank of code-intel's first finding at each gold item")
    r.add_argument("--review", required=True, help="code-intel review's JSON")
    r.add_argument("--gold", required=True, help="JSON lines, one gold item each: path, start, end (or line)")
    r.add_argument("--near", type=int, default=10, help="the judge's window, in lines (default 10)")
    r.add_argument("--cap", type=int, default=CAP, help="the --max-findings the review ran with (default 50)")
    r.add_argument("--out", help="also write one row per gold item (rank, and the review's cut when it may hide one)")
    args = parser.parse_args(argv)
    review = json.loads(Path(args.review).read_text())
    if args.step == "arm":
        Path(args.out).write_text(json.dumps(arm(review, args.top), indent=1) + "\n")
        return 0
    cuts = cut(review, args.cap)
    rows = [g | {"rank": first_rank(review, g, args.near)} for g in _jsonl(args.gold)]
    rows = [row | ({"review_cut": cuts} if row["rank"] is None and cuts != 0 else {}) for row in rows]
    if args.out:
        Path(args.out).write_text("".join(json.dumps(row) + "\n" for row in rows))
    print(json.dumps(counts([row["rank"] for row in rows], cuts)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
