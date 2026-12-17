"""Stage 4 of the review: the OTHER model family checks every candidate issue before anyone sees it.

One family proposes, the other disposes: a model is a poor judge of its own claims, and two families rarely make the
same mistake. Every candidate, blockers included, goes in one batch to the other family (Codex when Claude proposed),
each with the code its cited facts point at (the caller's call, the callee's definition), and the code at the base
and at the head around its place, plus the diff. The question is only whether the claim is TRUE: would the failure it
describes happen? yes, no or unsure, with one proof line quoting the code. How much it matters, whether it looks
deliberate and whether the base already had it never make a true claim false; the checker says apart whether the base
had it, and that is recorded, not acted on.
- yes: kept, with the proof line added to its reason.
- no: moved to NOTES with the checker's reason (never dropped from sight). A no must quote code the checker was
  shown; missing context is not a refutation, so a no without such a quote counts as unsure.
- unsure, or no verdict for it: kept, marked UNVERIFIED, and counted (never a silent no).
A check that cannot run at all keeps every issue, marked unverified, and the answer says so first.

:func:`recheck` is the same stage for ANY reviewer's findings (``review --verify``): each finding that grounding kept
goes to the family that did not write it (Codex checks a Claude finding, Claude a Codex one), so a union of two
families' findings is cleaned by the other family on each side.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from code_intel.review.snapshot import WORKTREE, git

if TYPE_CHECKING:
    from code_intel.review.issues import Issue
    from code_intel.review.model import Report

RADIUS = 12  # lines of code on each side of a candidate's place, at the base and at the head
QUOTE_MIN = 8  # characters: a shorter "quote" would be found in almost any code
MAX_DIFF = 30_000

QUESTION = """You are checking another reviewer's candidate issues on a code change, before they are posted. For each \
candidate decide whether its claim is TRUE: would the failure it describes really happen with the code at the head? \
Answer yes when the code below shows it would, and no only when the code below shows it would not (the claim misreads \
the code, or the case it needs cannot occur); either way, quote the line that shows it. When the claim rests on code \
that is not shown here, so the code below cannot settle it, answer unsure. How much it matters, whether it looks \
deliberate, and whether the base already had it do not make a true claim false: a minor or an old defect is still \
real. A style, naming or "consider" remark, or a missing test, claims no failure: answer no. Say apart, as "base", \
whether the base already had the same defect unchanged (yes or no). A citation marked "not a code-intel fact" \
supports nothing.

Answer with one JSON object and nothing else:
{{"verdicts": [{{"id": <candidate id>, "real": "yes|no|unsure", "base": "yes|no", \
"proof": "<one line of the code above that shows it>"}}]}}

## The change
```diff
{diff}
```

## The candidates: each claim, the code its cited facts point at, and the code at the base and at the head
{candidates}"""


class Verdict(NamedTuple):
    """The checker's answer on one candidate: is the claim true (yes / no / unsure), the line it quotes, and whether
    the base already had the same defect ("yes", "no", or "" when it did not say; recorded, never acted on)."""

    real: str
    proof: str
    base: str = ""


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
    verdicts, error = verdicts_for(repo, report, issues, complete, model, diff)
    if error:
        return Checked(kept=list(issues), unverified=len(issues), error=error)
    out = Checked(by=model)
    for issue, verdict in zip(issues, verdicts, strict=True):
        _sort(out, issue, verdict, model)
    return out


def verdicts_for(
    repo: Path, report: Report, issues: list[Issue], complete: Callable[[str, str], str], model: str, diff: str
) -> tuple[list[Verdict | None], str]:
    """The checker's :class:`Verdict` for each issue, in order (None: no verdict for it), from one batched call, and
    the error when the call failed (then every verdict is None). A no counts only with its proof quoted from the code
    that candidate was shown; a no without one is unsure: missing context is not a refutation."""
    blocks = [_candidate(n, i, repo, report) for n, i in enumerate(issues, 1)]
    try:
        got = _verdicts(complete(QUESTION.format(diff=diff[:MAX_DIFF], candidates="\n\n".join(blocks)), model))
    except Exception as exc:  # noqa: BLE001 -- any model or network failure: say so, keep the candidates unverified
        return [None] * len(issues), f"{type(exc).__name__}: {exc}"[:300]
    out = [got.get(n) for n in range(1, len(issues) + 1)]
    return [
        v._replace(real="unsure") if v and v.real == "no" and not _shown(v.proof, b, diff) else v for v, b in zip(out, blocks, strict=True)
    ], ""


def _shown(proof: str, block: str, diff: str) -> bool:
    """*proof* quotes code the checker was shown (its candidate's block, or the diff), spacing aside."""
    quote = " ".join(proof.strip().strip("`'\"").split())
    return len(quote) >= QUOTE_MIN and any(quote in " ".join(text.split()) for text in (block, diff))


#: Words in a finding's family / reviewer / model / arm field that say which model family wrote it.
FAMILY_WORDS = (("anthropic", ("anthropic", "claude", "opus", "sonnet", "haiku", "fable")), ("openai", ("openai", "codex", "gpt")))
_FACT_ID = re.compile(r"\[((?:caller|callee|test|result|fix):[^\]\s]+)\]")


def family_of(raw: dict[str, Any]) -> str:
    """The model family that wrote *raw* ("anthropic", "openai", or "" when its fields do not say)."""
    said = " ".join(str(raw.get(k) or "") for k in ("family", "reviewer", "model", "arm", "source")).lower()
    return next((family for family, words in FAMILY_WORDS if any(w in said for w in words)), "")


def recheck(
    result: dict[str, Any],
    repo: Path,
    report: Report,
    diff: str,
    checker_for: Callable[[str], tuple[Callable[[str, str], str], str] | None],
) -> dict[str, Any]:
    """Stage 4 over the findings grounding kept in *result* (:func:`code_intel.review.verify.verify_findings`).

    Each finding goes to ``checker_for(its family)``: ``(complete, model)`` of the other family, or None for no check;
    a checking model gets its findings in one batch. A no moves the finding to ``dropped`` with the checker's reason; no verdict keeps it, marked
    unverified. Every finding gets a ``check`` (verdict yes / no / none, by, proof, and base: whether the checker says
    the base already had it, recorded only), and kept findings keep their order:
    a scorer's top five stay the reviewer's own ranking."""
    rows = result["kept"]
    plan = {family: checker_for(family) for family in dict.fromkeys(map(family_of, rows))}
    checks: dict[int, dict[str, str]] = {}
    for picked in {p[1]: p for p in plan.values() if p is not None}.values():  # one batch per checking model
        complete, model = picked
        group = [r for r in rows if (plan[family_of(r)] or ("", ""))[1] == model]
        verdicts, error = verdicts_for(repo, report, [_as_issue(r, repo) for r in group], complete, model, diff)
        for r, v in zip(group, verdicts, strict=True):
            real = v.real if v and v.real in ("yes", "no") else "none"
            checks[id(r)] = {"verdict": real, "by": model, "proof": (v.proof if v else "") or error, "base": v.base if v else ""}
    for r in rows:
        r["check"] = checks.get(id(r), {"verdict": "none", "by": "", "proof": "no checker", "base": ""})
    kept = [r for r in rows if r["check"]["verdict"] != "no"]
    rejected = [
        r | {"verify": r["verify"] | {"kept": False, "reason": f"rejected by {r['check']['by']}: {r['check']['proof']}"}}
        for r in rows
        if r["check"]["verdict"] == "no"
    ]
    counts = result["counts"] | {
        "grounded": len(rows),
        "rejected": len(rejected),
        "unverified": sum(r["check"]["verdict"] == "none" for r in kept),
        "kept": len(kept),
        "dropped": len(result["dropped"]) + len(rejected),
    }
    return result | {"kept": kept, "dropped": result["dropped"] + rejected, "counts": counts}


def _as_issue(raw: dict[str, Any], repo: Path) -> Issue:
    """Another reviewer's finding as a candidate: its place and words, and any code-intel fact id it quotes as a
    citation, so the checker sees the code that fact points at."""
    from code_intel.review.issues import Cite, Issue
    from code_intel.review.verify import claim_of

    c = claim_of(raw, repo)
    cites = [Cite("cited", "", c.path, c.line, "", f"[{fact}]") for fact in _FACT_ID.findall(c.text)]
    return Issue("minor", c.path, c.line, c.text, cites, "", c.symbol)


def _sort(out: Checked, issue: Issue, verdict: Verdict | None, model: str) -> None:
    if verdict is None or verdict.real not in ("yes", "no"):
        issue.why += f"; UNVERIFIED: {model} gave no verdict"
        out.kept.append(issue)
        out.unverified += 1
    elif verdict.real == "yes":
        issue.why += f"; confirmed by {model}" + (f": {verdict.proof}" if verdict.proof else "")
        issue.why += "; the checker says the base already had it" if verdict.base == "yes" else ""
        out.kept.append(issue)
    else:
        out.rejected += 1
        out.notes.append(
            f"rejected by {model} ({verdict.proof or 'not a real defect of this change'}): {issue.what} "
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


def _verdicts(answer: str) -> dict[int, Verdict]:
    m = re.search(r"\{.*\}", answer or "", re.DOTALL)
    try:
        rows = json.loads(m.group(0)).get("verdicts", []) if m else []
    except (json.JSONDecodeError, AttributeError):
        return {}
    out = {}
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict) and isinstance(r.get("id"), int):
            base = str(r.get("base", "")).strip().lower()
            out[r["id"]] = Verdict(
                str(r.get("real", "")).strip().lower(), str(r.get("proof", ""))[:300], base if base in ("yes", "no") else ""
            )
    return out
