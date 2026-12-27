"""Stage 4 of the review: the OTHER model family checks every candidate, and only evidence removes one.

One family proposes, the other checks: a model is a poor judge of its own claims, and two families rarely make the
same mistake. Every candidate goes in one batch to the other family (Codex when Claude proposed), with what the
reviewer was shown (code-intel's facts about the change), the code its cited facts point at, every call site of the
function it is about (the graph's callers: the caller-precondition evidence), the code at the base and at the head
around its place, and the diff. For each candidate the checker answers five things, the first four quoting the code:
- real: is the claim TRUE, would the failure it describes happen? yes, no, or unsure when it rests on code not shown;
- severity, when real: major or minor;
- new: did this change introduce or expose it, or did the base already have it unchanged?
- reachable: can one of the listed call sites pass the input the failure needs? yes, no or unknown;
- same_as: which earlier candidate reports the same failure with the same cause, if one does.

The checker's answer is a model's judgement, not evidence, so it never removes a candidate (a model allowed to
dismiss findings misses confirmed bugs). What each answer does:
- no, quoting code the checker was shown: kept, marked DISPUTED with that quote, ranked after the undisputed. A no
  without such a quote is unsure: missing context is not a refutation.
- minor: a major issue becomes minor. The checker can lower how well it is proven, never raise it; a proved blocker stays.
- new = no: the issue moves to BUGS ALREADY THERE. A real defect no one caught is a win, not noise.
- All known calls exclude the claimed input, or the checker quotes a listed argument to support a negative
  reachability verdict. Only complete, private caller sets qualify. Keep the issue as UNREACHABLE INPUT, minor,
  ranked last with the caller lines. A static proof still applies when the checker is off.
- unsure, or no verdict: kept, marked UNVERIFIED, and counted.
- same_as: the two are shown as one, with the words of both. Where they stand decides nothing: two failures often stand on one line.
A check that cannot run at all keeps every issue, marked unverified, and the answer says so first. Evidence removes a
candidate only earlier: grounding (stage 3) drops what the graph contradicts.

:func:`recheck` is the same stage for ANY reviewer's findings (``review --verify``): each finding that grounding kept
goes to the family that did not write it (Codex checks a Claude finding, Claude a Codex one), so a union of two
families' findings is checked by the other family on each side.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from code_intel.review.backend import apart
from code_intel.review.preconditions import CallerView, caller_context
from code_intel.review.python_sites import Sources
from code_intel.review.replies import object_of
from code_intel.review.snapshot import WORKTREE, working_files
from code_intel.review.sources import as_lines, read_listed, read_text
from code_intel.review.whole import about, fence_for, room

if TYPE_CHECKING:
    from code_intel.models import Node
    from code_intel.review.issues import Issue
    from code_intel.review.model import Report

RADIUS = 12  # lines of code on each side of a candidate's place, at the base and at the head
QUOTE_MIN = 8  # characters: a shorter "quote" would be found in almost any code
MAX_CONTEXT = 12_000  # characters of the reviewer's code-intel facts shown to the checker
MAX_SITES = 8  # call sites of a candidate's function listed; a function with more is never "unreachable input"

QUESTION = """You are checking another reviewer's candidate issues on a code change, before they are posted. For each \
candidate answer five things from the code below, quoting the line that shows your answers:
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
- "same_as": the id of an EARLIER candidate that reports the same failure with the same cause, in whatever words and at \
whatever line; null when there is none. Two failures with one cause are two, and so is one kind of failure at two places.
A citation marked "not a code-intel fact" supports nothing.

Answer with one JSON object and nothing else:
{{"verdicts": [{{"id": <candidate id>, "real": "yes|no|unsure", "severity": "major|minor", "new": "yes|no", \
"reachable": "yes|no|unknown", "same_as": <id of an earlier candidate, or null>, \
"proof": "<one line of the code above that shows it>"}}]}}

## The change
{fence}diff
{diff}
{fence}
{context}
## The candidates: each claim, the code its cited facts point at, the call sites of its function, and the code at \
the base and at the head
{candidates}"""

_ANSWERS = {"real": ("yes", "no", "unsure"), "severity": ("major", "minor"), "new": ("yes", "no"), "reachable": ("yes", "no", "unknown")}


class Verdict(NamedTuple):
    """The checker's answer on one candidate: is the claim true (yes / no / unsure), the line it quotes, and, "" when
    it did not say: its severity (major / minor), whether the change introduced it (yes / no), and whether a listed
    call site can pass the input the failure needs (yes / no / unknown). *same_as*: the number of an earlier candidate that
    reports the same failure."""

    real: str
    proof: str
    severity: str = ""
    new: str = ""
    reachable: str = ""
    same_as: int | None = None


@dataclass
class Checked:
    """What the other family said: the issues kept (undisputed first), the ones the base already had, and the counts."""

    kept: list[Issue] = field(default_factory=list)
    pre_existing: list[Issue] = field(default_factory=list)  # real, and the base already had it: BUGS ALREADY THERE
    notes: list[str] = field(default_factory=list)
    rejected: int = 0  # candidates the other family said no to: kept, marked DISPUTED, ranked after the others
    unverified: int = 0  # candidates with no verdict: kept, marked UNVERIFIED
    repeats: int = 0  # candidates that report the failure of another one: the two are shown as one, with the words of both
    unreachable: int = 0  # candidates no listed call site can reach: kept, marked UNREACHABLE INPUT, ranked last
    by: str = ""  # the checking model, "" when the check did not run
    error: str = ""  # why the check did not run at all; every candidate is then kept, unverified


def crosscheck(repo: Path, report: Report, issues: list[Issue], complete: Callable[[str, str], str], model: str, diff: str) -> Checked:
    """Ask the other family about every candidate, and sort each by its answer (the module): nothing is removed."""
    if not issues:
        return Checked(by=model)
    views = _batch_sites(report, issues)
    verdicts, error = verdicts_for(repo, report, issues, complete, model, diff, views)
    out, later = Checked(by="" if error else model, error=error), []
    shown = _put_together(issues, verdicts, views)
    out.repeats = len(issues) - len(shown)
    for issue, verdict, view in shown:
        _sort(out, later, issue, verdict, model, view)
    out.kept += later
    return out


_Judged = tuple["Issue", Verdict | None, CallerView | None]


def _put_together(issues: list[Issue], verdicts: list[Verdict | None], views: list[CallerView | None]) -> list[_Judged]:
    """The candidates with their verdicts, those that the checker says are one failure as one. It has read them all, so what they say
    decides, not where they stand. Two that its other answers part (one true and one not, one new and one old) stay two."""
    from code_intel.review.issues import as_one

    shown: list[_Judged] = []
    at: list[int] = []  # where each candidate is among them
    for n, (issue, verdict, view) in enumerate(zip(issues, verdicts, views, strict=True)):
        first = (verdict.same_as or 0) - 1 if verdict else -1
        if verdict and 0 <= first < n and _parts(*shown[at[first]][1:]) == _parts(verdict, view):
            earlier, said, its_view = shown[at[first]]
            shown[at[first]] = (as_one(earlier, issue), *_agreed(said, its_view, verdict, view))
            at.append(at[first])
        else:
            at.append(len(shown))
            shown.append((issue, verdict, view))
    return shown


def each_once(
    repo: Path, report: Report, issues: list[Issue], complete: Callable[[str, str], str], model: str, diff: str
) -> tuple[list[Issue], str]:
    """*issues*, each checked by itself already, with those as one that the checker, who reads them all, says are one failure. Nothing else that it says counts here.
    Of one failure there is a row for what is new, for what is older and for what has no grade, since a gate counts these apart
    (:func:`code_intel.review.after.one_row`). Without an answer each stays, and the second value says why."""
    from code_intel.review.issues import as_one
    from code_intel.review.severity import UNGRADED

    verdicts, error = verdicts_for(repo, report, issues, complete, model, diff)
    failure: list[int] = []  # of each issue the first that reports it
    rows: dict[tuple[int, bool, bool], Issue] = {}
    for n, (issue, verdict) in enumerate(zip(issues, verdicts, strict=True)):
        first = (verdict.same_as or 0) - 1 if verdict else -1
        failure.append(failure[first] if 0 <= first < n else n)
        row = failure[n], issue.older, issue.severity == UNGRADED
        rows[row] = as_one(rows[row], issue) if row in rows else issue
    return list(rows.values()), error or ("" if any(verdicts) else "its answer cannot be read")


def _parts(v: Verdict | None, view: CallerView | None) -> tuple[bool, bool, bool]:
    """Not true, not new, not reachable: what puts two issues into different places of the review (:func:`_sort`)."""
    return (v is not None and v.real == "no", v is not None and v.new == "no", bool(v and _excluded(view, v.reachable, v.proof)))


def _agreed(
    one: Verdict | None, its_view: CallerView | None, other: Verdict, view: CallerView | None
) -> tuple[Verdict | None, CallerView | None]:
    """The verdict on one failure from those on its two remarks, and the call sites that it speaks of: true when either is, and as severe
    as the graver one says."""
    said, sites = (other, view) if one is None or (one.real != "yes" and other.real == "yes") else (one, its_view)
    return said._replace(severity="major") if one is not None and "major" in (one.severity, other.severity) else said, sites


def unchecked(report: Report, issues: list[Issue], why: str) -> Checked:
    """A disabled or unavailable checker does not disable deterministic input proofs."""
    out, later = Checked(error=why), []
    for issue, view in zip(issues, _batch_sites(report, issues, structured_only=True), strict=True):
        _sort(out, later, issue, None, "", view)
    out.kept += later
    return out


def verdicts_for(
    repo: Path,
    report: Report,
    issues: list[Issue],
    complete: Callable[[str, str], str],
    model: str,
    diff: str,
    views: list[CallerView | None] | None = None,
) -> tuple[list[Verdict | None], str]:
    """Check a batch. A rejection needs a quote from the candidate's block or the diff."""
    if views is None:
        views = _batch_sites(report, issues)
    files = working_files(repo) if report.head_sha == WORKTREE else frozenset()
    blocks = [_candidate(n, i, repo, report, view, files) for n, (i, view) in enumerate(zip(issues, views, strict=True), 1)]
    named = {i.path for i in issues} | {c.path for i in issues for c in i.evidence}
    diff = about(diff, named, room(model))  # what the candidates speak of first, where a long change does not fit whole
    prompt = QUESTION.format(diff=diff, fence=fence_for(diff), context=_context(report), candidates="\n\n".join(blocks))
    try:
        got = _verdicts(complete(prompt, model))
    except Exception as exc:  # noqa: BLE001 -- any model or network failure: say so, keep the candidates unverified
        return [None] * len(issues), apart(exc)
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
    candidates = {id(r): _as_issue(r, repo) for r in rows}
    views = dict(zip(candidates, _batch_sites(report, list(candidates.values())), strict=True))
    for picked in {p[1]: p for p in plan.values() if p is not None}.values():  # one batch per checking model
        complete, model = picked
        group = [r for r in rows if (plan[family_of(r)] or ("", ""))[1] == model]
        verdicts, error = verdicts_for(
            repo, report, [candidates[id(r)] for r in group], complete, model, diff, [views[id(r)] for r in group]
        )
        for r, v in zip(group, verdicts, strict=True):
            checks[id(r)] = _check_of(v, model, error)
    for r in rows:
        c = r["check"] = checks.get(id(r), _check_of(None, "", "no checker"))
        r["disputed"] = c["verdict"] == "no"
        r["pre_existing"] = c["new"] == "no" and not r["disputed"]
        view = views[id(r)]
        reason = _excluded(view, c["reachable"], c["proof"])
        r["unreachable"] = bool(reason) and not r["pre_existing"] and "blocker" not in (r.get("proof"), r.get("severity"))
        r.pop("input_evidence", None)
        if r["unreachable"] and view:
            r["input_evidence"] = {"reason": reason, "lines": view.lines}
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
    return Issue("minor", c.path, c.line, c.text, cites, "", c.symbol, input_claim=raw.get("input_claim"))


def _sort(out: Checked, later: list[Issue], issue: Issue, v: Verdict | None, model: str, view: CallerView | None) -> None:
    """Mark *issue* by the checker's answer and put it where it belongs (the module docstring): never removed."""
    real = v.real if v else ""
    if real == "yes":
        issue.why += f"; confirmed by {model}" + (f": {v.proof}" if v and v.proof else "")
    elif real == "no":
        out.rejected += 1
        issue.why += f"; DISPUTED by {model}: {v.proof if v else ''}"
    else:
        out.unverified += 1
        if model:
            issue.why += f"; UNVERIFIED: {model} gave no verdict"
    if v and v.severity == "minor" and issue.proof == "major":
        issue.proof, issue.why = "minor", issue.why + f"; minor, by {model}"
    reason = _excluded(view, v.reachable if v else "", v.proof if v else "")
    if v and real != "no" and v.new == "no" and issue.proof != "blocker":
        issue.proof, issue.why = "pre-existing", issue.why + f"; {model}: the base already had it"
        out.pre_existing.append(issue)
    elif reason and view and issue.proof != "blocker":
        from code_intel.review.issues import Cite

        issue.evidence.extend(Cite("caller", text, path, line, fact=reason) for path, line, text in view.lines)
        out.unreachable += 1
        issue.proof = "minor" if issue.proof == "major" else issue.proof
        issue.severity, issue.severity_why = "low", "no listed call site passes the input it needs"
        issue.why += f"; UNREACHABLE INPUT: {reason}"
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


def _candidate(n: int, issue: Issue, repo: Path, report: Report, view: CallerView | None, files: frozenset[str]) -> str:
    from code_intel.review.facts import cited_code

    ids = [m.group(1) for c in issue.evidence if (m := re.match(r"\[([^\]]+)\]", c.fact))]
    cited = cited_code(report, ids) if ids and report.context is not None else ""
    evidence = "; ".join(f"{c.kind} {c.path}:{c.line} {c.text}".strip() for c in issue.evidence[:4])
    head = _excerpt(repo, report.head_sha, issue.path, issue.line, files)
    base = _excerpt(repo, report.base_sha, issue.path, issue.line, files)
    # a line the change removed is the base's: numbered b12 as the units write it, so it is never read as head code
    place = (
        f"{issue.path}:b{issue.line} (a line the change removed: read the base)" if issue.side == "LEFT" else f"{issue.path}:{issue.line}"
    )
    return (
        f"### candidate {n}: {place}\nclaim: {issue.what}\n"
        + (f"evidence: {evidence}\n" if evidence else "")
        + (f"code the cited facts point at:\n{cited}\n" if cited else "")
        + (view.prompt() if view else "")
        + f"base:\n{(fence := fence_for(base + head))}\n{base or '(not in the base)'}\n{fence}\nhead:\n{fence}\n{head or '(not in the head)'}\n{fence}"
    )


def _function_of(report: Report, issue: Issue) -> Node | None:
    """The function or method at the head that holds *issue*'s place (the innermost), else the one its symbol names.
    None for a base-side issue (a line the change removed): no head function holds it, and one at the same number is
    other code, whose callers say nothing about the claim."""
    ctx = report.context
    if ctx is None or issue.side == "LEFT":
        return None
    from code_intel.constants import NodeKind
    from code_intel.review.checks import span

    funcs = [n for n in ctx.hix.by_file.get(issue.path, []) if n.kind in (NodeKind.FUNCTION, NodeKind.METHOD)]
    holding = [n for n in funcs if issue.line and span(n)[0] <= issue.line <= span(n)[1]]
    if holding:
        return min(holding, key=lambda n: span(n)[1] - span(n)[0])
    name = (issue.symbol or "").rsplit(".", 1)[-1].strip("`() ")
    return next((n for n in funcs if n.name == name), None)


def _batch_sites(report: Report, issues: list[Issue], *, structured_only: bool = False) -> list[CallerView | None]:
    """Share parsed files within one review, never across snapshots."""
    if report.context is None:
        return [None] * len(issues)
    sources = report.context.python_head
    return [_sites(report, issue, sources) if issue.input_claim or not structured_only else None for issue in issues]


def _sites(report: Report, issue: Issue, sources: Sources | None = None) -> CallerView | None:
    """Use exactly the same source lines for the prompt, reachability decision and citations."""
    fn = _function_of(report, issue)
    if fn is None or report.context is None:
        return None
    return caller_context(report.context, fn, issue.input_claim, MAX_SITES, 160, sources or report.context.python_head)


def _excluded(view: CallerView | None, reachable: str, proof: str) -> str:
    if not view or not view.closed:
        return ""
    if view.reason:
        return view.reason
    # Never let a quoted line override an inconclusive structured argument check.
    if not view.structured and reachable == "no" and any(_shown(proof, code, "") for _, _, code in view.lines):
        return "the checker found that no listed caller passes the input"
    return ""


def _excerpt(repo: Path, sha: str, path: str, line: int | None, files: frozenset[str]) -> str:
    """Numbered lines of *path* at *sha* around *line* (the file's start when there is no line). *files*: the working
    tree's, for that side."""
    if sha == WORKTREE:
        text = (read_listed(repo, path, files) or b"").decode(errors="replace")
    else:
        text = read_text(repo, sha, path) or ""
    lines = as_lines(text)
    at = max(1, line or 1)
    lo, hi = max(1, at - RADIUS), min(len(lines), at + RADIUS)
    return "\n".join(f"{k:>5} | {lines[k - 1]}" for k in range(lo, hi + 1))


def _verdicts(answer: str) -> dict[int, Verdict]:
    rows = (object_of(answer) or {}).get("verdicts", [])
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
                same if isinstance(same := r.get("same_as"), int) and not isinstance(same, bool) else None,
            )
    return out
