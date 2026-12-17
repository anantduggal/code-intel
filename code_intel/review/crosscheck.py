"""Stage 4 of the review: the OTHER model family checks every candidate issue before anyone sees it.

One family proposes, the other disposes: a model is a poor judge of its own claims, and two families rarely make the
same mistake. Every candidate except a proved blocker goes, in one batch, to the other family (Codex when Claude
proposed), with the code at the base and at the head around its place and the diff. The question asks whether it is
a real defect, introduced or exposed by this change, worth fixing before merge, and wants yes or no plus one proof
line quoting the code. Only a yes is kept. A check that cannot run never passes silently: the issues are kept,
marked unverified, and the answer says so.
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
shows it; quote the line that does.

Answer with one JSON object and nothing else:
{{"verdicts": [{{"id": <candidate id>, "real": "yes|no", "proof": "<one line of the code above that shows it, or why not>"}}]}}

## The change
```diff
{diff}
```

## The candidates, each with the code at the base and at the head around its place
{candidates}"""


@dataclass
class Checked:
    """The candidates the other family confirmed, and what happened to the rest."""

    kept: list[Issue] = field(default_factory=list)
    rejected: int = 0
    by: str = ""  # the checking model, "" when the check did not run
    error: str = ""  # why the check did not run or did not parse; the candidates are then kept, unverified


def crosscheck(repo: Path, report: Report, issues: list[Issue], complete: Callable[[str, str], str], model: str, diff: str) -> Checked:
    """Ask the other family about every candidate but proved blockers; keep the yes answers (see the module)."""
    asked = [i for i in issues if i.severity != "blocker"]
    if not asked:
        return Checked(kept=list(issues), by=model)
    blocks = "\n\n".join(_candidate(n, i, repo, report) for n, i in enumerate(asked, 1))
    prompt = QUESTION.format(diff=diff[:MAX_DIFF], candidates=blocks)
    try:
        verdicts = _verdicts(complete(prompt, model))
    except Exception as exc:  # noqa: BLE001 -- any model or network failure: say so, keep the candidates unverified
        return Checked(kept=list(issues), error=f"{type(exc).__name__}: {exc}"[:300])
    if not verdicts:
        return Checked(kept=list(issues), error="the checking model's answer had no verdicts")
    proved = [i for i in issues if i.severity == "blocker"]
    confirmed = _confirmed(asked, verdicts, model)
    return Checked(kept=proved + confirmed, rejected=len(asked) - len(confirmed), by=model)


def _confirmed(asked: list[Issue], verdicts: dict[int, tuple[str, str]], model: str) -> list[Issue]:
    """The candidates the checker said yes to (by their 1-based number), each with its proof line added to ``why``."""
    out = []
    for n, issue in enumerate(asked, 1):
        real, proof = verdicts.get(n, ("no", ""))
        if real == "yes":
            issue.why += f"; confirmed by {model}" + (f": {proof}" if proof else "")
            out.append(issue)
    return out


def _candidate(n: int, issue: Issue, repo: Path, report: Report) -> str:
    evidence = "; ".join(f"{c.kind} {c.path}:{c.line} {c.text}".strip() for c in issue.evidence[:4])
    head = _excerpt(repo, report.head_sha, issue.path, issue.line)
    base = _excerpt(repo, report.base_sha, issue.path, issue.line)
    return (
        f"### candidate {n}: {issue.path}:{issue.line}\nclaim: {issue.what}\n"
        + (f"evidence: {evidence}\n" if evidence else "")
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
