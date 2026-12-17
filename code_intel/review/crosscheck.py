"""Stage 4 of the review: the OTHER model family checks every candidate issue before anyone sees it.

One family proposes, the other disposes: a model is a poor judge of its own claims, and two families rarely make the
same mistake. Every candidate, blockers included, goes in one batch to the other family (Codex when Claude proposed),
each with the code its cited facts point at (the caller's call, the callee's definition), and the code at the base
and at the head around its place, plus the diff. The question: a real defect, introduced or exposed by this change,
worth fixing before merge? yes or no, with one proof line quoting the code.
- yes: kept, with the proof line added to its reason.
- no: moved to NOTES with the checker's reason (never dropped from sight).
- no verdict for it: kept, marked UNVERIFIED, and counted (never a silent no).
A check that cannot run at all keeps every issue, marked unverified, and the answer says so first.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.review.snapshot import WORKTREE, git

if TYPE_CHECKING:
    from code_intel.review.issues import Issue
    from code_intel.review.model import Report

RADIUS = 12  # lines of code on each side of a candidate's place, at the base and at the head
MAX_DIFF = 30_000

QUESTION = """You are checking another reviewer's candidate issues on a code change, before they are posted. For each \
candidate decide: is it a REAL defect, introduced or exposed by this change, worth fixing before merge? Style, naming, \
"consider" remarks, missing tests and problems the change did not touch are not. Answer yes only when the code below \
shows it; quote the line that does. A citation marked "not a code-intel fact" supports nothing.

Answer with one JSON object and nothing else:
{{"verdicts": [{{"id": <candidate id>, "real": "yes|no", "proof": "<one line of the code above that shows it, or why not>"}}]}}

## The change
```diff
{diff}
```

## The candidates: each claim, the code its cited facts point at, and the code at the base and at the head
{candidates}"""


@dataclass
class Checked:
    """What the other family said: the issues kept, the notes for the rejected, and the counts."""

    kept: list[Issue] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    rejected: int = 0
    unverified: int = 0  # candidates with no verdict: kept, marked UNVERIFIED
    by: str = ""  # the checking model, "" when the check did not run
    error: str = ""  # why the check did not run at all; every candidate is then kept, unverified


def crosscheck(repo: Path, report: Report, issues: list[Issue], complete: Callable[[str, str], str], model: str, diff: str) -> Checked:
    """Ask the other family about every candidate; keep the yes, demote the no, mark the unanswered (the module)."""
    if not issues:
        return Checked(by=model)
    blocks = "\n\n".join(_candidate(n, i, repo, report) for n, i in enumerate(issues, 1))
    try:
        verdicts = _verdicts(complete(QUESTION.format(diff=diff[:MAX_DIFF], candidates=blocks), model))
    except Exception as exc:  # noqa: BLE001 -- any model or network failure: say so, keep the candidates unverified
        return Checked(kept=list(issues), unverified=len(issues), error=f"{type(exc).__name__}: {exc}"[:300])
    out = Checked(by=model)
    for n, issue in enumerate(issues, 1):
        _sort(out, issue, verdicts.get(n), model)
    return out


def _sort(out: Checked, issue: Issue, verdict: tuple[str, str] | None, model: str) -> None:
    if verdict is None or verdict[0] not in ("yes", "no"):
        issue.why += f"; UNVERIFIED: {model} gave no verdict"
        out.kept.append(issue)
        out.unverified += 1
    elif verdict[0] == "yes":
        issue.why += f"; confirmed by {model}" + (f": {verdict[1]}" if verdict[1] else "")
        out.kept.append(issue)
    else:
        out.rejected += 1
        out.notes.append(
            f"rejected by {model} ({verdict[1] or 'not a real defect of this change'}): {issue.what} "
            f"({issue.path}{f':{issue.line}' if issue.line else ''})"
        )


def _candidate(n: int, issue: Issue, repo: Path, report: Report) -> str:
    from code_intel.review.facts import cited_code

    ids = [m.group(1) for c in issue.evidence if (m := re.match(r"\[([^\]]+)\]", c.fact))]
    cited = cited_code(report, ids) if ids and report.context is not None else ""
    evidence = "; ".join(f"{c.kind} {c.path}:{c.line} {c.text}".strip() for c in issue.evidence[:4])
    head = _excerpt(repo, report.head_sha, issue.path, issue.line)
    base = _excerpt(repo, report.base_sha, issue.path, issue.line)
    return (
        f"### candidate {n}: {issue.path}:{issue.line}\nclaim: {issue.what}\n"
        + (f"evidence: {evidence}\n" if evidence else "")
        + (f"code the cited facts point at:\n{cited}\n" if cited else "")
        + f"base:\n```\n{base or '(not in the base)'}\n```\nhead:\n```\n{head or '(not in the head)'}\n```"
    )


def _excerpt(repo: Path, sha: str, path: str, line: int | None) -> str:
    """Numbered lines of *path* at *sha* around *line* (the file's start when there is no line)."""
    try:
        text = (repo / path).read_text(errors="replace") if sha == WORKTREE else str(git(repo, "show", f"{sha}:{path}"))
    except (OSError, RuntimeError):
        return ""
    lines = text.splitlines()
    at = max(1, line or 1)
    lo, hi = max(1, at - RADIUS), min(len(lines), at + RADIUS)
    return "\n".join(f"{k:>5} | {lines[k - 1]}" for k in range(lo, hi + 1))


def _verdicts(answer: str) -> dict[int, tuple[str, str]]:
    m = re.search(r"\{.*\}", answer or "", re.DOTALL)
    try:
        rows = json.loads(m.group(0)).get("verdicts", []) if m else []
    except (json.JSONDecodeError, AttributeError):
        return {}
    out = {}
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict) and isinstance(r.get("id"), int):
            out[r["id"]] = (str(r.get("real", "")).strip().lower(), str(r.get("proof", ""))[:300])
    return out
