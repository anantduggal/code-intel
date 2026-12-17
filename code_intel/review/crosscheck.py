"""Stage 4 of the review: the OTHER model family checks every candidate, and only evidence removes one.

One family proposes, the other checks: a model is a poor judge of its own claims, and two families rarely make the
same mistake. Every candidate goes in one batch to the other family (Codex when Claude proposed), with what the
reviewer was shown (code-intel's facts about the change), the code its cited facts point at, every call site of the
function it is about (the graph's callers: the caller-precondition evidence), the code at the base and at the head
around its place, and the diff. For each candidate the checker answers four things, each quoting the code:
- real: is the claim TRUE, would the failure it describes happen? yes, no, or unsure when it rests on code not shown;
- severity, when real: major or minor;
- new: did this change introduce or expose it, or did the base already have it unchanged?
- reachable: can one of the listed call sites pass the input the failure needs? yes, no or unknown.

The checker's answer is a model's judgement, not evidence, so it never removes a candidate (a model allowed to
dismiss findings misses confirmed bugs). What each answer does:
- no, quoting code the checker was shown: kept, marked DISPUTED with that quote, ranked after the undisputed. A no
  without such a quote is unsure: missing context is not a refutation.
- minor: a major issue becomes minor. The checker can lower a severity, never raise one; a proved blocker stays.
- new = no: the issue moves to BUGS ALREADY THERE. A real defect no one caught is a win, not noise.
- reachable = no, about a function that is not public and not an entry point, whose every call site the graph knows
  and listed: kept, marked UNREACHABLE INPUT with those call sites as evidence, minor, ranked last.
- unsure, or no verdict: kept, marked UNVERIFIED, and counted.
A check that cannot run at all keeps every issue, marked unverified, and the answer says so first. Evidence removes a
candidate only earlier: grounding (stage 3) drops what the graph contradicts.

:func:`recheck` is the same stage for ANY reviewer's findings (``review --verify``): each finding that grounding kept
goes to the family that did not write it (Codex checks a Claude finding, Claude a Codex one), so a union of two
families' findings is checked by the other family on each side.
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
    from code_intel.models import Node
    from code_intel.review.issues import Issue
    from code_intel.review.model import Report

RADIUS = 12  # lines of code on each side of a candidate's place, at the base and at the head
QUOTE_MIN = 8  # characters: a shorter "quote" would be found in almost any code
MAX_DIFF = 30_000
MAX_CONTEXT = 12_000  # characters of the reviewer's code-intel facts shown to the checker
MAX_SITES = 8  # call sites of a candidate's function listed; a function with more is never "unreachable input"

QUESTION = """You are checking another reviewer's candidate issues on a code change, before they are posted. For each \
candidate answer four things from the code below, quoting the line that shows your answers:
- "real": is the claim TRUE, would the failure it describes happen with the code at the head? "yes" when the code \
shows it would; "no" only when the code shows it would not (the claim misreads the code, or the case it needs cannot \
occur); "unsure" when the claim rests on code that is not shown here. How much it matters, whether it looks \
deliberate and whether the base already had it do not make a true claim false. A style, naming or "consider" remark, \
or a missing test, claims no failure: "no".
- "severity", when real: "major" (a wrong result, a crash, a broken caller or lost data on a path the code takes) or \
"minor" (an edge case, a degraded message, a cleanup).
- "new": "yes" when this change introduced or exposed it, "no" when the base already had the same defect unchanged.
- "reachable": can one of the candidate's listed call sites pass the input the failure needs? "yes"; "no" only when \
call sites are listed and none can; "unknown" otherwise.
A citation marked "not a code-intel fact" supports nothing.

Answer with one JSON object and nothing else:
{{"verdicts": [{{"id": <candidate id>, "real": "yes|no|unsure", "severity": "major|minor", "new": "yes|no", \
"reachable": "yes|no|unknown", "proof": "<one line of the code above that shows it>"}}]}}

## The change
```diff
{diff}
```
{context}
## The candidates: each claim, the code its cited facts point at, the call sites of its function, and the code at \
the base and at the head
{candidates}"""

_ANSWERS = {"real": ("yes", "no", "unsure"), "severity": ("major", "minor"), "new": ("yes", "no"), "reachable": ("yes", "no", "unknown")}


class Verdict(NamedTuple):
    """The checker's answer on one candidate: is the claim true (yes / no / unsure), the line it quotes, and, "" when
    it did not say: its severity (major / minor), whether the change introduced it (yes / no), and whether a listed
    call site can pass the input the failure needs (yes / no / unknown)."""

    real: str
    proof: str
    severity: str = ""
    new: str = ""
    reachable: str = ""


@dataclass
class Checked:
    """What the other family said: the issues kept (undisputed first), the ones the base already had, and the counts."""

    kept: list[Issue] = field(default_factory=list)
    pre_existing: list[Issue] = field(default_factory=list)  # real, and the base already had it: BUGS ALREADY THERE
    notes: list[str] = field(default_factory=list)
    rejected: int = 0  # candidates the other family said no to: kept, marked DISPUTED, ranked after the others
    unverified: int = 0  # candidates with no verdict: kept, marked UNVERIFIED
    unreachable: int = 0  # candidates no listed call site can reach: kept, marked UNREACHABLE INPUT, ranked last
    by: str = ""  # the checking model, "" when the check did not run
    error: str = ""  # why the check did not run at all; every candidate is then kept, unverified


def crosscheck(repo: Path, report: Report, issues: list[Issue], complete: Callable[[str, str], str], model: str, diff: str) -> Checked:
    """Ask the other family about every candidate, and sort each by its answer (the module): nothing is removed."""
    if not issues:
        return Checked(by=model)
    verdicts, error = verdicts_for(repo, report, issues, complete, model, diff)
    if error:
        return Checked(kept=list(issues), unverified=len(issues), error=error)
    out, later = Checked(by=model), []
    for issue, verdict in zip(issues, verdicts, strict=True):
        _sort(out, later, issue, verdict, model, report)
    out.kept += later
    return out


def verdicts_for(
    repo: Path, report: Report, issues: list[Issue], complete: Callable[[str, str], str], model: str, diff: str
) -> tuple[list[Verdict | None], str]:
    """The checker's :class:`Verdict` for each issue, in order (None: no verdict for it), from one batched call, and
    the error when the call failed (then every verdict is None). A no counts only with its proof quoted from the code
    that candidate was shown; a no without one is unsure: missing context is not a refutation."""
    blocks = [_candidate(n, i, repo, report) for n, i in enumerate(issues, 1)]
    prompt = QUESTION.format(diff=diff[:MAX_DIFF], context=_context(report), candidates="\n\n".join(blocks))
    try:
        got = _verdicts(complete(prompt, model))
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
    a checking model gets its findings in one batch. Nothing is dropped here: every finding gets a ``check`` (verdict
    yes / no / none, by, proof, severity, new, reachable) and flags ``disputed`` (a no), ``pre_existing`` (the base
    had it) and ``unreachable`` (no listed call site passes its input). Kept findings keep their order, except that
    disputed and unreachable ones move after the others: a scorer's top five are the reviewer's own best."""
    rows = result["kept"]
    plan = {family: checker_for(family) for family in dict.fromkeys(map(family_of, rows))}
    checks: dict[int, dict[str, str]] = {}
    for picked in {p[1]: p for p in plan.values() if p is not None}.values():  # one batch per checking model
        complete, model = picked
        group = [r for r in rows if (plan[family_of(r)] or ("", ""))[1] == model]
        verdicts, error = verdicts_for(repo, report, [_as_issue(r, repo) for r in group], complete, model, diff)
        for r, v in zip(group, verdicts, strict=True):
            checks[id(r)] = _check_of(v, model, error)
    for r in rows:
        c = r["check"] = checks.get(id(r), _check_of(None, "", "no checker"))
        r["disputed"] = c["verdict"] == "no"
        r["pre_existing"] = c["new"] == "no" and not r["disputed"]
        r["unreachable"] = c["reachable"] == "no" and _closed(report, _as_issue(r, repo))
    kept = sorted(rows, key=lambda r: r["disputed"] or r["unreachable"])  # stable: the reviewer's order within each
    counts = result["counts"] | {
        "grounded": len(rows),
        "rejected": sum(r["disputed"] for r in rows),
        "unverified": sum(r["check"]["verdict"] == "none" for r in rows),
        "pre_existing": sum(r["pre_existing"] for r in rows),
        "unreachable": sum(r["unreachable"] for r in rows),
        "kept": len(kept),
        "dropped": len(result["dropped"]),
    }
    return result | {"kept": kept, "counts": counts}


def _check_of(v: Verdict | None, model: str, error: str) -> dict[str, str]:
    real = v.real if v and v.real in ("yes", "no") else "none"
    proof = (v.proof if v else "") or error
    return {
        "verdict": real,
        "by": model,
        "proof": proof,
        "severity": v.severity if v else "",
        "new": v.new if v else "",
        "reachable": v.reachable if v else "",
    }


def _as_issue(raw: dict[str, Any], repo: Path) -> Issue:
    """Another reviewer's finding as a candidate: its place and words, and any code-intel fact id it quotes as a
    citation, so the checker sees the code that fact points at."""
    from code_intel.review.issues import Cite, Issue
    from code_intel.review.verify import claim_of

    c = claim_of(raw, repo)
    cites = [Cite("cited", "", c.path, c.line, "", f"[{fact}]") for fact in _FACT_ID.findall(c.text)]
    return Issue("minor", c.path, c.line, c.text, cites, "", c.symbol)


def _sort(out: Checked, later: list[Issue], issue: Issue, v: Verdict | None, model: str, report: Report) -> None:
    """Mark *issue* by the checker's answer and put it where it belongs (the module docstring): never removed."""
    real = v.real if v else ""
    if real == "yes":
        issue.why += f"; confirmed by {model}" + (f": {v.proof}" if v and v.proof else "")
    elif real == "no":
        out.rejected += 1
        issue.why += f"; DISPUTED by {model}: {v.proof if v else ''}"
    else:
        out.unverified += 1
        issue.why += f"; UNVERIFIED: {model} gave no verdict"
    if v is None:
        out.kept.append(issue)
        return
    if v.severity == "minor" and issue.severity == "major":
        issue.severity, issue.why = "minor", issue.why + f"; minor, by {model}"
    if real != "no" and v.new == "no" and issue.severity != "blocker":
        issue.severity, issue.why = "pre-existing", issue.why + f"; {model}: the base already had it"
        out.pre_existing.append(issue)
    elif v.reachable == "no" and _closed(report, issue):
        out.unreachable += 1
        issue.severity = "minor" if issue.severity == "major" else issue.severity
        issue.why += f"; UNREACHABLE INPUT: {model} found that no listed call site passes it (every call site is listed)"
        later.append(issue)
    else:
        (later if real == "no" else out.kept).append(issue)


# -- what the checker is shown ---------------------------------------------------------------------------------------


def _context(report: Report) -> str:
    """What the reviewer was shown: code-intel's facts about the change (callers with their lines, tests, the graph
    checks' findings), so a claim is not called unproven for want of code the reviewer had."""
    if report.context is None:
        return ""
    from code_intel.review.pack import pack_context

    facts = pack_context(report, report.context, max_chars=MAX_CONTEXT)
    return f"\n## What the reviewer was shown: code-intel's facts about the change\n{facts}\n" if facts else ""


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
        + _sites(report, issue)
        + f"base:\n```\n{base or '(not in the base)'}\n```\nhead:\n```\n{head or '(not in the head)'}\n```"
    )


def _function_of(report: Report, issue: Issue) -> Node | None:
    """The function or method at the head that holds *issue*'s place (the innermost), else the one its symbol names."""
    ctx = report.context
    if ctx is None:
        return None
    from code_intel.constants import NodeKind
    from code_intel.review.checks import span

    funcs = [n for n in ctx.hix.by_file.get(issue.path, []) if n.kind in (NodeKind.FUNCTION, NodeKind.METHOD)]
    holding = [n for n in funcs if issue.line and span(n)[0] <= issue.line <= span(n)[1]]
    if holding:
        return min(holding, key=lambda n: span(n)[1] - span(n)[0])
    name = (issue.symbol or "").rsplit(".", 1)[-1].strip("`() ")
    return next((n for n in funcs if n.name == name), None)


def _sites(report: Report, issue: Issue) -> str:
    """Every call site of the candidate's function the graph knows, with its calling line (the caller-precondition
    evidence), or what the graph cannot say."""
    fn = _function_of(report, issue)
    if fn is None or report.context is None:
        return ""
    ix, head = report.context.hix, report.context.head
    calls = [(ix.file_of(e.source_id), (e.metadata or {}).get("call_line")) for e in ix.callers(fn.id)]
    if not calls:
        return f"call sites of `{fn.name}`: none in the graph (it may be called from outside the repository)\n"
    shown = [f"  {path}:{line}: {head.line(path, line).strip()[:160]}" for path, line in calls[:MAX_SITES]]
    more = f"  ... and {len(calls) - MAX_SITES} more\n" if len(calls) > MAX_SITES else ""
    return f"call sites of `{fn.name}` (every one the graph knows):\n" + "\n".join(shown) + "\n" + more


def _closed(report: Report, issue: Issue) -> bool:
    """The graph knows every way into the candidate's function: it has callers, all listed to the checker, and it is
    neither public API nor an entry point a framework calls. Only then is "no listed call site passes it" evidence."""
    fn = _function_of(report, issue)
    if fn is None or report.context is None:
        return False
    from code_intel.review.checks import entry_point

    ix = report.context.hix
    return 0 < len(ix.callers(fn.id)) <= MAX_SITES and not ix.is_public(fn) and not entry_point(ix, fn.id)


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
            said = {k: str(r.get(k, "")).strip().lower() for k in _ANSWERS}
            said = {k: v if v in _ANSWERS[k] else "" for k, v in said.items()}
            out[r["id"]] = Verdict(
                said["real"] or str(r.get("real", "")).strip().lower(),
                str(r.get("proof", ""))[:300],
                said["severity"],
                said["new"],
                said["reachable"],
            )
    return out
