"""Unit review: the model reviews ONE changed unit at a time, then one call per finding verifies it.

code-intel splits the change into units (each changed function, method, class block or module block, with its diff,
its whole new body and, with the graph, its direct callers, callees, tests and linked changed units:
:func:`code_intel.review.unit_review.review_units`). A reply that shows dozens of places at once is skimmed; a unit
alone, with one generic question set, is read. Each unit gets its own model call; every claim goes through the
review's answer as any model's claims do (grounding, the same-place dedupe). Then each finding gets one verify call,
by the other model family: is it wrong at this commit? A "yes" that quotes head code the checker was shown drops it;
anything else keeps it (base text, a removed line, is not code at this commit). What each unit and each verify call did is kept in the report's stats.
"""

from __future__ import annotations

import inspect
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from code_intel.review.backend import UnreadAnswer, apart, in_a_report
from code_intel.review.cited import sides
from code_intel.review.latency import heard, in_order
from code_intel.review.sources import as_lines
from code_intel.review.unit_review import A_TEST
from code_intel.review.whole import LOCK_FILES

if TYPE_CHECKING:
    from pathlib import Path

    from code_intel.review.issues import Issue
    from code_intel.review.model import Report

MAX_UNITS = 40  # units reviewed per change; past this the largest changes go first and the rest are recorded as cut
PROSE = (".md", ".rst", ".adoc")  # no code; a .txt can be requirements.txt, which says what is installed
VERIFY_LINES = 12  # lines each side of a finding shown to its verify call
ANSWER_CHARS = 300  # of a verify answer's proof kept in the report's unit records
UNIT_ANSWER_CHARS = 200  # of each question's answer kept in a unit's record: one short line, for reading a miss
UNIT_ANSWER_KEYS = 12  # answers kept per reply, in its order: the questions asked, and room for a few more
#: Unit calls, and verify calls, in flight at once. Each is one model call that waits on the model, so a change's units
#: overlap and the review takes about its slowest calls, not their sum; results are folded in order all the same.
UNIT_WORKERS = 6

#: The question set when no prompt module is installed (:mod:`code_intel.review.unit_prompts` replaces it): generic,
#: the same for every unit, keyed to no particular bug.
UNIT_PROMPT = """You are reviewing ONE changed unit of a code change before it merges: {unit}.

THE UNIT'S DIFF:
{diff}

ITS WHOLE NEW BODY (head line numbers):
{body}
{context}
Answer from the code above:
1. Does the change break what a caller expects (values, None, empty, exceptions, types, order)?
2. Does it break an error path (an exception now raised, unhandled, swallowed, or of another type)?
3. Does it break state or data consistency (a write without its paired write, a partial update, stale state)?
4. Does it break concurrency (check then act on shared state, a lock not held)?
5. Did it leave something that should have changed with it (another caller, a sibling, a test, a config)?

Answer with one JSON object and nothing else:
{{"verdict": "bug" or "no bug", "issues": [{{"path": "<file>", "line": <line>, "what": "<ONE sentence: what goes \
wrong, for which input or caller>", "evidence": [{{"path": "<file>", "line": <line>, "text": "<the line that shows \
it>"}}], "fix": "<one sentence>", "confidence": <0-10>}}]}}. "issues" is [] when the verdict is "no bug"."""

VERIFY_PROMPT = """You are checking ONE finding of a code review. Is it WRONG at this commit: does the code below NOT \
behave as the finding says?

FINDING: {finding}

THE CODE AROUND IT (head):
{code}

CODE-INTEL'S EVIDENCE FOR IT (its unit's callers, callees, tests, linked units, and code-intel's flags there):
{evidence}

ITS UNIT'S BODY:
{body}

THE UNIT'S DIFF:
{diff}

Answer with one JSON object and nothing else: {{"wrong_at_this_commit": "yes" or "no" or "unsure", "proof": "<one \
line of the head's code above that shows it, copied exactly>"}}."""

_CONTEXT = (
    ("linked", "OTHER CHANGED UNITS IT CALLS OR IS CALLED BY"),
    ("callers", "ITS DIRECT CALLERS"),
    ("callees", "ITS DIRECT CALLEES"),
    ("tests", "THE TESTS THAT REACH IT"),
    ("callee_contracts", "CONTRACTS OF THE REPOSITORY'S FUNCTIONS IT CALLS"),
    ("fields", "OTHER CODE THAT READS OR WRITES THE SAME ATTRIBUTES, KEYS OR FIELDS (BY NAME)"),
    ("siblings", "HOW OTHER CODE CALLS WHAT IT CALLS"),
)
PEER_PARTS = ("callee_contracts", "fields", "siblings")  # the unit's peers (code_intel.review.peers), a prompt part each


class _Blank(dict):
    """A template's fields: a field the unit does not give reads as empty."""

    def __missing__(self, key: str) -> str:
        return ""


def _prompt_module() -> Any | None:
    """:mod:`code_intel.review.unit_prompts` (the question set and the verify prompt) when installed, else None."""
    try:
        from code_intel.review import unit_prompts  # pyright: ignore[reportAttributeAccessIssue]
    except ImportError:
        return None
    return unit_prompts


def _contracts_not_shown(report: Report, log: Callable[[str], None], packages: Any) -> None:
    """With package contracts asked for, a prompt module whose ``unit_prompt`` does not take them: logged and added to
    ``stats["unit_parts_not_shown"]``, so an older prompt module is seen, not run as the arm without contracts."""
    mod = _prompt_module()
    if packages is None or mod is None or not callable(getattr(mod, "unit_prompt", None)):
        return
    if "contracts" not in inspect.signature(mod.unit_prompt).parameters:
        log("the unit prompt takes no contracts: the units' package contracts are not shown")
        report.stats["unit_parts_not_shown"] = [*report.stats.get("unit_parts_not_shown", []), "contracts"]


def prompts() -> tuple[str, str]:
    """The unit and verify templates of this module's fallback (the prompt module renders its own)."""
    return UNIT_PROMPT, VERIFY_PROMPT


def build_units(report: Report, *, graph: bool, repo: Path, packages: Any = None, peers: bool = False) -> tuple[list[Any], list[Any]]:
    """The change's units and the changes no unit holds (:func:`code_intel.review.unit_review.review_units`). *repo*:
    where the units' blobs are read (without the graph there is no snapshot to read them from). *packages*: the
    repository's installed packages, for each unit's package contracts (None: none shown). *peers*: with the graph,
    each unit's peers too (:mod:`code_intel.review.peers`)."""
    from code_intel.review import unit_review  # pyright: ignore[reportAttributeAccessIssue]

    extra = {"packages": packages} if packages is not None else {}  # a builder without contracts is still served
    extra |= {"peers": True} if peers else {}  # likewise a builder without peers
    made = unit_review.review_units(report, repo=repo, graph=graph, **extra)
    units, skipped = made if isinstance(made, tuple) else (made, getattr(made, "skipped", []))
    return list(units), list(skipped)


def _asked_and_cut(units: list[Any], most: int) -> tuple[list[Any], list[Any]]:
    """The *most* units with the largest changes, and the rest; each in the units' own order."""
    first = {id(u) for u in sorted(units, key=lambda u: -len(as_lines(str(u.fields().get("diff", "")))))[:most]}
    return [u for u in units if id(u) in first], [u for u in units if id(u) not in first]


def left_out(report: Report, repo: Path) -> list[str]:
    """The changed files of which the unit review puts something before no model: what is no unit, such as another language or a configuration, what is past
    :data:`MAX_UNITS`, and a changed line that a unit shows in part. Beside units, tests in Python, prose and lock files are none of it; of a change without any
    unit it is every file."""
    units, skipped = build_units(report, graph=False, repo=repo)
    if not units:
        return [str(file["path"]) for file in report.files]
    lines = {str(file["path"]) for file in report.files if file["added"] or file["removed"]}  # a binary file has none to read
    no_unit = {str(row["path"]) for row in skipped if row.get("span") is None and row.get("reason") != A_TEST} & lines
    no_unit = {path for path in no_unit if not path.lower().endswith(PROSE) and PurePosixPath(path).name.lower() not in LOCK_FILES}
    asked, cut = _asked_and_cut(units, MAX_UNITS)
    return sorted(no_unit | {u.path for u in cut} | {u.path for u in asked if getattr(u, "cuts_a_line", False)})


def render_unit(unit: Any, *, graph: bool) -> str:
    """The unit's prompt: the prompt module's ``unit_prompt`` when installed (without the graph, its four graph parts
    are None, so the arms differ in the context block alone; with it, an empty part is code-intel finding none), else
    this module's template."""
    mod = _prompt_module()
    if mod is None or not callable(getattr(mod, "unit_prompt", None)):
        return unit_prompt(unit, UNIT_PROMPT)
    f = unit.fields()
    parts = {k: (str(f.get(k, "")) if graph else None) for k in ("callers", "callees", "tests", "linked")}
    if f.get("contracts") is not None and "contracts" in inspect.signature(mod.unit_prompt).parameters:
        parts["contracts"] = f["contracts"]  # a prompt module without the slot is still served
    parts |= _peer_parts(f, mod) if graph else {}
    return mod.unit_prompt(unit=str(f.get("unit", "")), diff=str(f.get("diff", "")), body=str(f.get("body", "")), **parts)


def _parts_not_shown(report: Report, log: Callable[[str], None], graph: bool, peers: bool) -> None:
    """With the graph and peers, the peer parts the installed prompt module does not take: logged and added to
    ``stats["unit_parts_not_shown"]`` (another part's check may add its own), so an older prompt module is seen, not run
    as the arm without peers."""
    mod = _prompt_module()
    if not (graph and peers) or mod is None or not callable(getattr(mod, "unit_prompt", None)):
        return
    missing = [k for k in PEER_PARTS if k not in inspect.signature(mod.unit_prompt).parameters]
    if missing:
        log(f"the unit prompt takes no {', '.join(missing)}: the units' peers of those kinds are not shown")
        report.stats.setdefault("unit_parts_not_shown", []).extend(missing)  # other parts' checks add theirs


def _peer_parts(fields: dict[str, Any], mod: Any) -> dict[str, str | None]:
    """The unit's peer parts the prompt module takes; one not looked for (None) is not passed."""
    takes = inspect.signature(mod.unit_prompt).parameters
    return {k: str(fields[k]) for k in PEER_PARTS if fields.get(k) is not None and k in takes}


def render_verify(*, finding: str, code: str, body: str, diff: str, evidence: str | None, base_body: str = "") -> str:
    """The verify prompt: the prompt module's ``verify_prompt`` when installed, else this module's template.
    *evidence*: code-intel's evidence for the finding (:func:`evidence`); None only without the graph. *base_body*: the
    unit's whole body before the change ("" for a new unit), given to a prompt module that asks for it."""
    mod = _prompt_module()
    if mod is not None and callable(getattr(mod, "verify_prompt", None)):
        kw: dict[str, Any] = {"finding": finding, "code": code, "body": body, "diff": diff, "evidence": evidence}
        if "base_body" in inspect.signature(mod.verify_prompt).parameters:  # a prompt module without it is still served
            kw["base_body"] = base_body
        return mod.verify_prompt(**kw)
    shown = "(not given: a review without code-intel's graph)" if evidence is None else evidence or "(none found)"
    return VERIFY_PROMPT.format_map(_Blank(finding=finding, code=code, body=body, diff=diff, evidence=shown))


def evidence(report: Report, unit: Any, issue: Issue, *, graph: bool) -> str | None:
    """Code-intel's evidence for *issue*, one entry per line: its unit's callers, callees, tests and linked units (as
    the unit's prompt showed them), then the id of each graph flag in the unit's span, or near the issue's line when it
    sits in no unit. None without the graph (the ablation); "" when code-intel found none."""
    if not graph:
        return None
    rows: list[str] = []
    fields = unit.fields() if unit is not None else {}
    for key, title in _CONTEXT:
        part = fields.get(key)
        if part:
            rows += [f"{title}:", *as_lines(str(part))]
    # the flags on the issue's side: a removed unit's span and a LEFT issue's line are base lines, the rest head lines
    base = getattr(issue, "side", "") == "LEFT"
    on_side = unit is not None and (getattr(unit, "kind", "") == "removed") is base
    span = tuple(getattr(unit, "span", ()) or ()) if on_side else ()
    lo, hi = span if len(span) == 2 else ((issue.line or 0) - VERIFY_LINES, (issue.line or 0) + VERIFY_LINES)
    for f in report.findings:
        if f.path == issue.path and f.line is not None and lo <= f.line <= hi and (f.side == "LEFT") is base:
            rows.append(f"flag [{f.id}] {f.rule} ({f.path}:{f.line}): {f.title}")
    return "\n".join(rows)


def unit_prompt(unit: Any, template: str) -> str:
    """The unit's prompt from *template*, filled from its fields; a ``{context}`` slot gets its graph sections."""
    fields = _Blank(unit.fields())
    blocks = [f"\n{title}:\n{fields[key]}" for key, title in _CONTEXT if fields.get(key)]
    if fields.get("contracts"):
        blocks.append(f"\nTHE CONTRACTS OF THE INSTALLED PACKAGE FUNCTIONS IT CALLS:\n{fields['contracts']}")
    fields.setdefault("context", "".join(blocks))
    return template.format_map(fields)


@dataclass
class UnitRun:
    """What the units' calls answered: the claims (each with its unit's id), and a record per unit."""

    issues: list[dict[str, Any]] = field(default_factory=list)
    records: list[dict[str, Any]] = field(default_factory=list)
    units: list[Any] = field(default_factory=list)
    skipped: list[Any] = field(default_factory=list)
    calls: int = 0
    retries: int = 0  # unit calls asked again because their reply held no answer object
    call_errors: int = 0  # unit calls that raised and were made once more (:data:`UNIT_RETRY_WAIT`)
    failed: list[dict[str, Any]] = field(default_factory=list)  # units with no answer at all: {unit, path, reason}
    seconds: float = 0.0
    workers: int = 1  # unit calls in flight at once
    backend: str = ""  # the backend that answered (the CLI sets it)
    error: str = ""  # why the unit review as a whole answered nothing, when the whole-change review went on without it


@dataclass
class _Asked:
    """One unit's calls, made apart from the other units': each draw's readable reply, and what asking took."""

    replies: list[str]
    calls: int  # calls that returned a reply
    retries: int
    seconds: float
    errors: int = 0  # calls that raised and were made once more
    failed: list[Exception] = field(default_factory=list)  # why, for each draw left with no answer


class UnitsFailed(RuntimeError):
    """Every unit was left with no answer. :attr:`run` holds the calls made, so their count and time stay recorded."""

    def __init__(self, message: str, run: UnitRun) -> None:
        super().__init__(message)
        self.run = run


#: Seconds before a unit call that raised is made once more: a rate limit or a dropped connection often clears by then.
UNIT_RETRY_WAIT = 10.0


def _wait(seconds: float) -> None:
    """The pause before a unit call is made once more (its own name, so a spec can stand in for it alone)."""
    heard(lambda stopped: stopped.pause(seconds))


def _ask_unit(prompt: str, unit_id: str, complete: Callable[[str, str], str], model: str, draws: int) -> _Asked:
    """One unit's draws. A reply with no answer is asked once more, and a call that raises is made once more after
    :data:`UNIT_RETRY_WAIT`. A draw that still has no answer is left out with why: the unit is then read from its other
    draws, or, with none, listed as failed (:attr:`UnitRun.failed`). One unit never stops the review."""
    from code_intel.review.llm import _answer_object

    started = time.perf_counter()
    replies: list[str] = []
    failed: list[Exception] = []
    calls = retries = errors = 0

    def ask() -> str:
        nonlocal errors
        try:
            return complete(prompt, model)
        except Exception:  # noqa: BLE001 -- once more; a second error leaves this draw out
            errors += 1
            _wait(UNIT_RETRY_WAIT)
            return complete(prompt, model)

    for _ in range(max(1, draws)):
        try:
            text = ask()
            calls += 1
            if not _answered(_answer_object(text)):
                text = ask()
                calls, retries = calls + 1, retries + 1
                if not _answered(_answer_object(text)):
                    failed.append(UnreadAnswer(f"no readable answer for the unit {unit_id}, asked twice: {text.strip()[:120]!r}"))
                    continue
        except Exception as exc:  # noqa: BLE001 -- the call failed twice: this draw is left out, and why kept
            failed.append(exc)
            continue
        replies.append(text)
    return _Asked(replies, calls, retries, time.perf_counter() - started, errors, failed)


def run(
    report: Report,
    complete: Callable[[str, str], str],
    model: str,
    *,
    repo: Path,
    graph: bool = True,
    draws: int = 1,
    max_units: int = MAX_UNITS,
    log: Callable[[str], None] = lambda _m: None,
    workers: int = UNIT_WORKERS,
    packages: Any = None,
    peers: bool = False,
) -> UnitRun:
    """Review each unit alone: one call per unit and draw, up to *workers* units at once. All that any
    draw raised is kept; replies are read in unit order, so the result is the same at
    any *workers*. A reply with no answer (cut off, not JSON, or an object with neither a verdict nor issues) is asked
    once more, and a call that raises is made once more (:func:`_ask_unit`); a unit with no answer after that is left
    out and listed in :attr:`UnitRun.failed` with why, never read as "no issues", and the other units go on. Only when
    every unit failed does the review stop, with the first one's reason: then nothing was reviewed. *peers*: with the
    graph, each unit also shows its peers (:mod:`code_intel.review.peers`)."""
    started = time.perf_counter()
    units, skipped = build_units(report, graph=graph, repo=repo, packages=packages, peers=peers)
    _contracts_not_shown(report, log, packages)
    _parts_not_shown(report, log, graph, peers)
    units, cut = _asked_and_cut(units, max_units)
    skipped += [{"unit": u.id, "reason": f"past {max_units} units"} for u in cut]
    out = UnitRun(units=units, skipped=skipped, workers=workers)
    log(f"unit review: {len(units)} unit(s), {draws} draw(s) each, {workers} at a time")
    prompts = [render_unit(unit, graph=graph) for unit in units]
    asked = in_order([partial(_ask_unit, p, u.id, complete, model, draws) for u, p in zip(units, prompts, strict=True)], workers)
    apart(*(exc for got in asked for exc in got.failed))
    for unit, got in zip(units, asked, strict=True):
        _fold(out, unit, got)
    out.seconds = time.perf_counter() - started
    if units and len(out.failed) == len(units):
        raise UnitsFailed(f"every unit failed; the first: {out.failed[0]['reason']}", out)
    if out.failed:
        log(f"unit review: {len(out.failed)} unit(s) left out with no answer: {', '.join(f['unit'] for f in out.failed)}")
    return out


def _answers(reply: dict[str, Any]) -> dict[str, str]:
    """A reply's answer to each question, one short line per key (recording only: which question the model answered,
    and how, is read later beside a miss). {} when the reply has no answers object."""
    given = reply.get("answers")
    if not isinstance(given, dict):
        return {}
    kept = list(given.items())[:UNIT_ANSWER_KEYS]
    return {str(key): " ".join(str(text).split())[:UNIT_ANSWER_CHARS] for key, text in kept}


def _fold(out: UnitRun, unit: Any, got: _Asked) -> None:
    """One unit's replies into the run: its claims, its record and its calls. Two that report one failure are shown as one by the
    checker (:func:`code_intel.review.crosscheck.crosscheck`)."""
    from code_intel.review.llm import _answer_object, parse_issues

    raised: list[dict[str, Any]] = []
    verdicts: list[str] = []
    answers: list[dict[str, str]] = []
    for text in got.replies:
        reply = _answer_object(text)
        verdicts.append(str(reply.get("verdict", "")).strip().lower())
        answers.append(_answers(reply))
        raised += [_claim(claim, unit) for claim in parse_issues(text)]
    out.calls, out.retries, out.call_errors = out.calls + got.calls, out.retries + got.retries, out.call_errors + got.errors
    if got.failed and not got.replies:  # no draw answered: the unit is left out, and said so; the others go on
        out.failed.append({"unit": unit.id, "path": getattr(unit, "path", ""), "reason": in_a_report(got.failed[0])})
    out.issues += raised
    out.records.append(
        {
            "id": unit.id,
            "kind": getattr(unit, "kind", ""),
            "path": getattr(unit, "path", ""),
            "span": list(getattr(unit, "span", ()) or ()),
            "tokens": getattr(unit, "tokens", 0),
            "verdict": "bug" if "bug" in verdicts else (verdicts[0] if verdicts else ""),
            "issues": [{"path": c.get("path", ""), "line": c.get("line"), "what": str(c.get("what", ""))[:160]} for c in raised],
            "seconds": round(got.seconds, 3),
        }
        | ({"answers": answers} if answers else {})  # one per answered draw, in draw order; a draw left out is in "failed"
        | ({"call_errors": got.errors} if got.errors else {})
        | ({"failed": [in_a_report(exc) for exc in got.failed]} if got.failed else {})
    )


#: How strongly a shown span ties a line to its unit: the unit's own change, then its own body, then any line it shows
#: of a neighbour (a caller, a callee, a linked unit). A body also shows context lines around the unit's own lines.
_TIER = {"diff": 0, "body": 1}


def _answered(answer: dict[str, Any]) -> bool:
    """Whether a unit reply's object is an answer: it gives a verdict or an issues list. An object with neither (a
    note, an apology in JSON) is read as no answer, never as "no issues"."""
    return "verdict" in answer or "issues" in answer


def _claim(claim: dict[str, Any], unit: Any) -> dict[str, Any]:
    """A unit's claim, tagged with its unit's id and, when the model named no symbol, the unit's own: the unit is
    changed code and its prompt asks what this change breaks, so a claim it raises at a caller is about the change,
    not a bug already there (:meth:`code_intel.review.issues.Facts.grade`). A module block names no symbol."""
    qual = str(getattr(unit, "qual", "") or "")
    named = {"symbol": qual} if qual and not qual.startswith("<") and not claim.get("symbol") else {}
    return claim | named | {"unit": unit.id}


def _unit_of(units: list[Any], issue: Issue) -> Any | None:
    """The unit whose shown lines hold the issue's place, on the issue's side, or None. A base-side issue (``LEFT``: a
    line the change removed) matches a span whose part starts with ``base-``; a head-side one, any other span, so a
    removed unit's callers, shown at the head, hold the finding that a call to it now breaks. Of the units that show
    the line, the one whose own diff holds it wins, then the one whose own body does, then a neighbour's; within a
    tier the narrowest span, then the builder's order. A unit without spans matches by its head span."""
    if issue.line is None:
        return None
    base = getattr(issue, "side", "") == "LEFT"
    best: tuple[tuple[int, int, int], Any] | None = None
    for order, u in enumerate(units):
        spans = u.spans() if callable(getattr(u, "spans", None)) else []
        if not spans:
            span = tuple(getattr(u, "span", ()) or ())
            spans = [(getattr(u, "path", ""), span[0], span[1], "body")] if len(span) == 2 else []
        for path, lo, hi, part in spans:
            if path != issue.path or not lo <= issue.line <= hi or str(part).startswith("base-") is not base:
                continue
            key = (_TIER.get(str(part).removeprefix("base-"), 2), hi - lo, order)
            if best is None or key < best[0]:
                best = (key, u)
    return best[1] if best is not None else None


#: A shown line's numbering, as the window ("   12  "), the units' bodies ("  b12 | ") and diffs ("   12 +  ") write it.
_NUMBERED = re.compile(r"^\s*b?\d+(?:\s+[-+|]\s+|\s{2,})")
#: The same numbering at the head of a proof the checker copied "exactly as shown". The verify call has already
#: joined the proof's whitespace, so one space may stand where the window had two.
_PROOF_NUMBER = re.compile(r"^\s*b?\d+(?:\s+[-+|])?\s+")
#: The fewest non-space characters a proof that is not a whole shown line must have to count as quoted.
QUOTE_MIN = 8


#: A row of code-intel's evidence that shows code: a caller ("path:12 in fn:  <call line>") or either side of a callee
#: ("path:12:  <call line>  ->  path:30:  <def line>"). Headings, flag rows and test ids show no code.
_EVIDENCE_CODE = re.compile(r"^\S+?:\d+(?: in [^:]+)?:\s+(\S.*)$")


def _code_rows(shown: str) -> list[str]:
    """The rows of *shown* that are code at this commit, whitespace joined: the head-numbered rows of the window, the
    unit's body and its diff (their numbering left out), and the code in code-intel's caller and callee rows. A base
    row (numbered ``b12``: a removed ``-`` line, a removed unit's body, a LEFT finding's base window) is the code before
    the change, so a proof quoting only it shows nothing about this commit. A file path, a heading, a flag row or a
    "… N lines …" gap is not code, so a proof cannot quote it."""
    rows: list[str] = []
    for raw in as_lines(shown):
        if m := _NUMBERED.match(raw):
            if not raw.lstrip().startswith("b"):  # a base row: the code before the change
                rows.append(raw[m.end() :])
            continue
        rows += [e.group(1) for part in raw.split("  ->  ") if (e := _EVIDENCE_CODE.match(part.strip()))]
    return [joined for r in rows if (joined := " ".join(r.split()))]


def _quoted(proof: str, shown: str) -> bool:
    """Whether *proof* quotes head code the checker was shown: within one code row (:func:`_code_rows`; whitespace aside),
    and either that whole row or at least :data:`QUOTE_MIN` non-space characters of it. The proof counts as written or
    with a leading number left out, so a line copied with its number counts and so does code that itself starts with
    one (``1 + offset``). A fragment such as ``return``, a bracket, a line number, a path or a heading quotes nothing,
    so it cannot drop a finding."""
    lines = _code_rows(shown)
    for said in {" ".join(proof.split()), " ".join(_PROOF_NUMBER.sub("", proof.strip(), count=1).split())}:
        enough = len(said.replace(" ", "")) >= QUOTE_MIN
        if said and any(said == line or (enough and said in line) for line in lines):
            return True
    return False


def _around(repo: Path, report: Report, path: str, line: int | None, side: str = "") -> str:
    """The lines around *line* of *path*, numbered ("" without a line): the head's, or with *side* ``LEFT`` (a line
    the change removed) the base's, headed as such and numbered ``b12`` as the units write base lines, so a base line
    is never read as a head line."""
    if line is None:
        return ""
    base = side == "LEFT"
    lines = sides(report, repo)("base" if base else "head", path)
    lo, hi = max(1, line - VERIFY_LINES), min(len(lines), line + VERIFY_LINES)
    if base:
        rows = [f"{'b' + str(n):>5}  {lines[n - 1]}" for n in range(lo, hi + 1)]
        return "\n".join(["[base: these lines as they were before the change; the change removed the finding's line]", *rows])
    return "\n".join(f"{n:5d}  {lines[n - 1]}" for n in range(lo, hi + 1))


def verify(
    repo: Path,
    report: Report,
    issues: list[Issue],
    units: list[Any],
    complete: Callable[[str, str], str],
    model: str,
    *,
    graph: bool = True,
    workers: int = UNIT_WORKERS,
) -> tuple[list[Issue], list[dict[str, Any]]]:
    """One verify call per finding (:data:`VERIFY_PROMPT`), with code-intel's evidence for it (:func:`evidence`; none
    without the *graph*): kept unless the answer is "yes, wrong at this commit" with a quoted line of the head code it
    was shown (:func:`_code_rows`). A kept finding the answer says the base already had (``"at_base": "yes"``) becomes pre-existing, as a
    reviewer's ``"new": false`` does (a blocker stays one). Code-intel's own findings (source ``graph`` or
    ``model+graph``) are not put to the verifier: they rest on proof or on a rule, and a model's judgement never
    removes one (as in :mod:`code_intel.review.crosscheck`); they are recorded as ``graph``. Returns the kept issues
    and one record per finding, in the findings' order. Up to *workers* calls run at once; a call that fails keeps its
    finding, as "unsure", and the others go on."""
    plans = [_plan(repo, report, issue, units, graph=graph) for issue in issues]
    asks = [partial(_ask_verify, plan.prompt, complete, model) for plan in plans if plan.prompt]
    answers = iter(in_order(asks, workers))
    kept: list[Issue] = []
    records: list[dict[str, Any]] = []
    for issue, plan in zip(issues, plans, strict=True):
        unit_id = getattr(plan.unit, "id", "")
        if not plan.prompt:  # code-intel's own finding: no call
            kept.append(issue)
            records.append({"unit": unit_id, "path": issue.path, "line": issue.line, "outcome": "graph", "kept": True})
            continue
        records.append({"unit": unit_id, "path": issue.path, "line": issue.line} | _judge(issue, next(answers), plan.shown, model))
        if records[-1]["kept"]:
            kept.append(issue)
    return kept, records


@dataclass
class _Plan:
    """What one finding's verify call is asked, built before any call: its unit, the code it is shown and the prompt
    ("" for code-intel's own finding, which is not put to the verifier)."""

    unit: Any
    shown: str = ""
    prompt: str = ""


def _plan(repo: Path, report: Report, issue: Issue, units: list[Any], *, graph: bool) -> _Plan:
    unit = _unit_of(units, issue)
    if "graph" in issue.source:
        return _Plan(unit)
    fields = _Blank(unit.fields()) if unit is not None else _Blank()
    code = _around(repo, report, issue.path, issue.line, getattr(issue, "side", ""))
    cited = evidence(report, unit, issue, graph=graph)
    shown = "\n".join((code, cited or "", fields["body"], fields["diff"]))
    place = f"{issue.path}:{issue.line}" if issue.line else issue.path
    base_body = str(getattr(unit, "old_body", "") or "") if unit is not None else ""  # not in `shown`: a proof is head code
    prompt = render_verify(
        finding=f"{place}: {issue.what}", code=code, body=fields["body"], diff=fields["diff"], evidence=cited, base_body=base_body
    )
    return _Plan(unit, shown, prompt)


def _ask_verify(prompt: str, complete: Callable[[str, str], str], model: str) -> dict[str, Any]:
    """One verify call's answer object. A call that fails answers "unsure", so its finding is kept, marked."""
    from code_intel.review.llm import _answer_object

    try:
        return _answer_object(complete(prompt, model))
    except Exception as exc:  # noqa: BLE001 -- a verify call that fails keeps its finding, marked
        return {"wrong_at_this_commit": "unsure", "proof": f"verify failed: {apart(exc)}"}


def _judge(issue: Issue, answer: dict[str, Any], shown: str, model: str) -> dict[str, Any]:
    """The verify answer's outcome for *issue*, as its record's fields. Dropped only on "yes" with a quoted line of the
    code it was shown. A kept finding is marked with the outcome, and one the base already had becomes pre-existing
    (a blocker stays one)."""
    said = str(answer.get("wrong_at_this_commit", "")).strip().lower()
    at_base = str(answer.get("at_base", "")).strip().lower()  # "": a prompt that does not ask
    proof = " ".join(str(answer.get("proof", "")).split())
    if said == "yes" and _quoted(proof, shown):
        outcome = "dropped"
    else:
        outcome = {"no": "confirmed", "yes": "unquoted-yes"}.get(said, "unsure")
        issue.why += f"; verify ({model}): {outcome}" + (f": {proof}" if proof else "")
        if at_base == "yes" and issue.proof != "blocker":
            issue.proof, issue.why = "pre-existing", issue.why + "; verify: the base already had it"
    return {
        "outcome": outcome,
        "kept": outcome != "dropped",
        "at_base": at_base,
        # the verify call's own answer, as it said it (proof cut to ANSWER_CHARS), so a read can count it
        "answer": {"wrong_at_this_commit": said, "proof": proof[:ANSWER_CHARS], "at_base": at_base},
    }


def record(report: Report, run_: UnitRun, verify_records: list[dict[str, Any]], *, graph: bool, verify_calls: int) -> None:
    """The run in the report's stats: ``unit_review`` (counts) and ``units``: one record per unit, in review order:
    {id, kind, path, span, tokens, verdict, issues: [{path, line, what}] its call raised, verify: [{path, line,
    outcome, kept, at_base, answer: the verify call's {wrong_at_this_commit, proof, at_base}}] for each grounded
    finding in its span, seconds}. Grounding runs before the verify calls."""
    by_unit: dict[str, list[dict[str, Any]]] = {}
    for r in verify_records:
        keys = ("path", "line", "outcome", "kept", "at_base", "answer")
        by_unit.setdefault(str(r["unit"]), []).append({k: r[k] for k in keys if k in r})
    for rec in run_.records:
        rec["verify"] = by_unit.get(str(rec["id"]), [])
    if "" in by_unit:  # findings in no unit (a claim placed outside every unit's span)
        report.stats["unit_review_unplaced_verify"] = by_unit[""]
    report.stats["units"] = run_.records
    report.stats["units_failed"] = run_.failed
    report.stats["unit_review"] = {
        "graph": graph,
        "units": len(run_.units),
        "skipped": len(run_.skipped),
        "model_calls": run_.calls,
        "retries": run_.retries,
        "call_errors": run_.call_errors,
        "units_failed": len(run_.failed),
        "verify_calls": verify_calls,
        "seconds": round(run_.seconds, 3),
        "workers": run_.workers,
    }
    if run_.error:
        report.stats["unit_review"]["error"] = run_.error
