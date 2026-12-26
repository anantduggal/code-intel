"""The optional LLM pass of ``code-intel review --llm`` (synthesis extra, ``ANTHROPIC_API_KEY``).

The model gets the diff, the graph findings and the graph context per changed symbol (:mod:`code_intel.review.pack`)
and is asked for the problems the graph cannot see (logic, semantics, wrong values). Its findings are then checked
against the graph before they are kept: the cited ``path:line`` must exist on the side it names, and it must sit in
changed code or on a site the graph itself cited (a caller, an importer). A finding that points elsewhere is dropped
as unverifiable. Kept findings carry ``source: "llm"`` and a confidence below the graph's.

Two switches trade cost for recall. ``max_findings`` asks for at most that many findings, most likely real first.
``draws`` asks the model several times and keeps the union: a place more draws report ranks higher. Within that, the
model's own order is kept, so "most likely first" survives into the report's ranking.
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import os
import posixpath
import re
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, NamedTuple

from code_intel.review import cited, severity
from code_intel.review.backend import UnreadAnswer
from code_intel.review.latency import together
from code_intel.review.linemap import new_file_text, new_files, parse_unified
from code_intel.review.model import SEVERITIES, Evidence, Finding, Report
from code_intel.review.outside import lines_in_programs, lines_that_name
from code_intel.review.pack import pack_context
from code_intel.review.replies import closes_a_row, object_of, plain_escapes, repaired
from code_intel.review.snapshot import WORKTREE, diff_of_open_files, git, working_files
from code_intel.review.sources import as_lines, read_listed, read_text
from code_intel.review.whole import Whole, fence_for, lines_in, room, split
from code_intel.review.word_search import lines_naming

DEFAULT_MODEL = "claude-sonnet-5-5"

INSTRUCTIONS = """You are reviewing a code change before it merges. Report only real problems this change \
introduces: code that will fail (import errors, wrong call arguments, missing names), behaviour that changed \
wrongly, or code that is never used. No style comments, no praise, no summary.

Answer with one JSON object and nothing else:
{"findings": [{"path": "<file>", "line": <line in the new file, or the old file for removed code>, \
"severity": "error|warning|info", "symbol": "<function or class name>", "title": "<one sentence>"}]}
Use "error" for something that breaks at runtime, "warning" for a likely bug or risk, "info" for a note.
If you find nothing, answer {"findings": []}."""

GRAPH_NOTE = """Below the diff is the code graph of the repository at both sides of the change: for each changed \
symbol, its callers (with the calling line, including files the diff does not touch), the tests that reach it, \
and findings the graph checks already made. Treat the graph findings as verified facts; you may confirm them, \
refine them, or add problems the graph cannot see (logic, semantics, wrong values). Do not repeat a graph finding \
unless you add something."""


REACH_NOTE = """Last is code the diff does not show: the changed symbols' callers one hop up and callees two hops \
down, with line numbers. Use it to follow what the changed code passes values to and what passes values in."""

UNSEEN_HEADING = "Changed files code-intel could not graph"
UNSEEN_NOTE = """code-intel's graph lacks these changed files (see the NOT IN CODE-INTEL'S GRAPH lines): no flag, fact or \
caller above covers them, so finding none there means nothing. Review each from its diff and from its head text below, \
numbered as the head file."""
UNSEEN_FILES = 5  # changed files the head graph lacks whose head text the prompt shows
UNSEEN_CHARS = 40_000  # of their head text in all; past it, a file is named and read from the diff alone


RANKED = "Report at most {n} findings, the one most likely to be a real problem first."
NEAR_LINES = 2  # draws that cite lines this close in one file report the same place
_VOTE_BONUS = 0.15  # confidence a place gains when every draw reports it (still below the graph's checks)
_RANK_STEP = 0.01  # confidence a finding loses per place before it in its draw, so the model's order is kept


def build_prompt(
    diff_text: str,
    context: str | None,
    reach: str = "",
    max_findings: int | None = None,
    instructions: str = "",
    depends: str = "",
    checks: str = "",
    flags: str = "",
    unseen: str = "",
    others: str = "",
) -> str:
    """The model's prompt: *instructions* (default: the findings answer), *flags* (code-intel's review_context answer,
    :func:`review_context_block`), the diff or a part of it (:mod:`code_intel.review.whole`; *others*: what the other parts change), the head text of the changed files the graph lacks (*unseen*:
    :func:`unseen_files`), what depends on the change (*depends*: a heading line, then one line per dependent),
    code-intel's facts, the reach, then *checks*: the review skills and checklists routed to this change
    (:mod:`code_intel.review.skills`). The per-change parts follow the instructions, so the instructions stay a prefix
    that the provider's prompt cache can reuse."""
    parts = [instructions or INSTRUCTIONS] + ([RANKED.format(n=max_findings)] if max_findings and not instructions else [])
    if context is not None:
        parts += ["", GRAPH_NOTE]
    if flags:
        parts += ["", flags.rstrip()]
    parts += ["", "## Diff", f"{(fence := fence_for(diff_text))}diff", diff_text, fence] + (["", others] if others else [])
    if unseen:
        parts += ["", f"## {UNSEEN_HEADING}", UNSEEN_NOTE, "", unseen]
    if depends:
        parts += ["", "## " + depends]
    if context is not None:
        parts += ["", "## Code graph", context or "(no changed symbols)"]
    if reach:
        parts += ["", "## Code outside the diff", REACH_NOTE, "", reach]
    if checks:
        parts += ["", checks]
    return "\n".join(parts)


def _objects(rows: object) -> list[dict[str, object]] | None:
    """The objects in a list of an answer, empty for an empty list: the model found nothing. None for what is no list, or a list
    of something else: then nobody knows what the model found."""
    if not isinstance(rows, list):
        return None
    kept = [r for r in rows if isinstance(r, dict)]
    return kept if kept or not rows else None


def _finding_rows(text: str) -> list[dict[str, object]] | None:
    """The ``findings`` of an answer (:func:`_answer_object`), read by :func:`_objects`."""
    return _objects(_answer_object(text).get("findings"))


def parse_findings(text: str) -> list[dict[str, Any]]:
    """The ``findings`` list of the first JSON object in *text* (tolerant of prose around it)."""
    out = []
    for f in _finding_rows(text) or []:
        line = _int(f.get("line"))
        sev = str(f.get("severity", "info")).lower()
        out.append(
            {
                "path": str(f.get("path", "")).removeprefix("b/").removeprefix("a/"),
                "line": line,
                "severity": sev if sev in ("error", "warning", "info") else "info",
                "symbol": str(f.get("symbol", "")),
                "title": str(f.get("title", ""))[:300],
            }
        )
    return out


def _cited_sites(report: Report) -> set[tuple[str, int]]:
    return {(e.path, e.line) for f in report.findings for e in f.evidence if e.line}


def verify(raw: list[dict[str, Any]], report: Report) -> list[Finding]:
    """Keep the LLM findings whose location the graph can vouch for (changed code, or a site the graph cited)."""
    ctx = report.context
    if ctx is None:
        return []
    cited = _cited_sites(report)
    out: list[Finding] = []
    for f in raw:
        path, line = f["path"], f["line"]
        if not path or not line:
            continue
        side, snap = "RIGHT", ctx.head
        if not (1 <= line <= len(ctx.head.lines(path))):
            side, snap = "LEFT", ctx.base
            if not (1 <= line <= len(ctx.base.lines(path))):
                continue
        lines = ctx.added_by_file.get(path, set()) if side == "RIGHT" else ctx.removed_by_file.get(path, set())
        ix = ctx.hix if side == "RIGHT" else ctx.bix
        owners = [n for n in ix.by_file.get(path, []) if (n.start_line or 0) <= line <= (n.end_line or 0)]
        in_changed_symbol = any(n.id in ctx.modified_ids or n.id in ctx.added_ids or n.id in ctx.removed_ids for n in owners)
        if not (line in lines or (path, line) in cited or in_changed_symbol):
            continue
        text = snap.line(path, line).strip()
        conf = 0.5 + (0.1 if f["symbol"] and f["symbol"].split(".")[-1] in text else 0.0)
        out.append(
            Finding(
                rule="llm",
                severity=f["severity"],
                confidence=conf,
                title=f["title"] or "LLM finding",
                message="Found by the LLM pass; its location is in this change or on a site the graph cited.",
                path=path,
                line=line,
                side=side,
                symbol=next((n.id for n in sorted(owners, key=lambda n: (n.end_line or 0) - (n.start_line or 0))), ""),
                evidence=[Evidence(path, line, "cited by the LLM", text[:160], side, "llm", line in lines)],
                source="llm",
            )
        )
    return out


def diff_text(repo: Path, base_sha: str, head_sha: str) -> str:
    """The change as a model reads it. ``git diff`` leaves out a file that was never added, so for uncommitted changes the new
    ones follow it, the small ones first."""
    args = ["--no-color", "--no-ext-diff", "-U3", "-M", "--end-of-options", base_sha]
    if head_sha != WORKTREE:
        return str(git(repo, "diff", *args, head_sha))
    files = working_files(repo)
    new = [(name, data) for name in new_files(repo) if (data := read_listed(repo, name, files)) is not None]
    return diff_of_open_files(repo, *args) + "".join(new_file_text(*f) for f in sorted(new, key=lambda f: (len(f[1]), f[0])))


def llm_pass(
    repo: Path,
    report: Report,
    *,
    model: str = DEFAULT_MODEL,
    reach: str = "",
    max_findings: int | None = None,
    draws: int = 1,
    complete: Callable[[str, str], str] | None = None,
    log: Callable[[str], None] = lambda _m: None,
) -> list[Finding]:
    """Run the LLM over the change with the graph context; append the verified findings to *report*.

    *reach* (:mod:`code_intel.review.reach`) is added after the graph context when given. *max_findings* and *draws*
    are the module's two switches. ``complete(prompt, model) -> text`` is the model call (default: the Anthropic SDK);
    tests pass a fake.
    """
    from code_intel.review.engine import _merge

    if report.context is None:
        return []
    whole = split(repo, report.head_sha, diff_text(repo, report.base_sha, report.head_sha), room(model))
    if not whole.parts:
        _say_unread(report, whole, [])
        return []
    context = pack_context(report, report.context)
    prompts = [
        build_prompt(part, context, reach=reach, max_findings=max_findings, others=others)
        for part, others in zip(whole.parts, whole.others, strict=True)
    ]
    log(f"LLM pass: {sum(map(len, prompts))} chars in {len(prompts)} part(s) to {model}, {draws} draw(s)")
    answers, _lost = _ask(_readable(complete or _anthropic_complete, _finding_rows), prompts, model, draws)
    _say_unread(report, whole, answers)
    raw = [[f for a in draw if isinstance(a, str) for f in parse_findings(a)] for draw in answers]
    kept = union([verify(r, report) for r in raw])
    asked = f"{model}, {len(answers)} of {draws} draws" if draws > 1 else model
    report.notes.append(
        f"LLM pass ({asked}): {sum(map(len, raw))} finding(s), {len(kept)} kept after the graph check"
        + (" and the union" if draws > 1 else "")
    )
    report.findings = _merge(report.findings + kept)
    return kept


def _readable(complete: Callable[[str, str], str], read: Callable[[str], object | None]) -> Callable[[str, str], str]:
    """*complete*, where an answer that *read* makes nothing of (None) is a call that failed: it was cut off, or it is no answer to
    the question. An empty list is an answer: the model found nothing."""

    def call(prompt: str, model: str) -> str:
        text = complete(prompt, model)
        if read(text) is None:
            said = text.strip()
            what = f"{len(said)} characters without the list that was asked for, ending in {said[-120:]!r}" if said else "it is empty"
            raise UnreadAnswer(f"the model's answer cannot be read: {what}")
        return text

    return call


AT_ONCE = 4  # calls that run at the same time when a change is read in parts: a service refuses too many of one user


def _ask(
    complete: Callable[[str, str], str], prompts: list[str], model: str, draws: int, at_once: int = AT_ONCE
) -> tuple[list[list[str | Exception]], list[Exception]]:
    """For each of *draws* rounds the answer to each of *prompts*, all asked at the same time. A call that failed stands there as its
    error. A round without any answer is left out. The second list has the error of each call whose prompt another round has an answer
    to; if every call fails, the first error is raised."""
    if draws <= 1 and len(prompts) == 1:
        return [[complete(prompts[0], model)]], []
    with ThreadPoolExecutor(max_workers=max(draws, min(at_once, draws * len(prompts)))) as pool:
        rounds = [[pool.submit(complete, prompt, model) for prompt in prompts] for _ in range(max(draws, 1))]
    said: list[list[str | Exception]] = [[f.exception() or f.result() for f in futures] for futures in rounds]  # type: ignore[misc]
    answered = [answers for answers in said if any(isinstance(a, str) for a in answers)]
    failed = [(n, a) for answers in said for n, a in enumerate(answers) if isinstance(a, Exception)]
    if not answered:
        raise next((error for _, error in failed), RuntimeError("no question was asked"))
    return answered, [error for n, error in failed if any(isinstance(answers[n], str) for answers in answered)]


def _say_unread(report: Report, whole: Whole, answers: list[list[str | Exception]]) -> None:
    """What of the change no model has read stands in the review."""
    problems, notes = unread_in(whole, answers)
    report.problems += problems + cut_in(whole, answers)
    report.notes += notes


def unread_in(whole: Whole, answers: Sequence[Sequence[str | Exception]]) -> tuple[list[str], list[str]]:
    """What of the change no model has read: a problem for each part that nobody answered for, which makes the review incomplete, and a note that names
    the files which no part holds."""
    problems, notes = list[str](), list[str]()
    for n, paths in enumerate(whole.paths):
        if not paths:
            notes += _of_the_whole([draw[n] for draw in answers])
        elif not any(isinstance(draw[n], str) for draw in answers):
            why = next(draw[n] for draw in answers)
            cut = {path for k, others in enumerate(whole.paths) if k != n for path in others}  # its other lines are in another part
            held = {path: lines_in(whole.parts[n], path) for path in paths if path in cut}
            held |= {path: lines for (part, path), lines in whole.lines.items() if part == n}
            names = [f"{path} lines {held[path]}" if path in held else path for path in paths]
            problems.append(f"not read: {', '.join(names)} (the model could not answer for this part: {type(why).__name__}: {why})")
    if whole.unread:
        names = ", ".join(f"{path} ({why})" for path, why in whole.unread.items())
        notes.append(f"Not read, or not to the end: {names}")
    return problems, notes


def _of_the_whole(said: Sequence[str | Exception]) -> list[str]:
    """What is told where the reader of all the diffs has no answer, or a broken one: a note, for whether each file was read the parts say."""
    there, why = [one for one in said if isinstance(one, str)], next((one for one in said if isinstance(one, Exception)), None)
    if not there:
        return [f"Nobody looked at the change as a whole: that reader gave no answer ({type(why).__name__}: {why})"]
    cut = "The answer of the reader who looks at the change as a whole is cut off or broken: its finished points stand here, there can be more"
    return [cut] if all(_read_rows(one)[1] for one in there) else []


def cut_in(whole: Whole, answers: Sequence[Sequence[str | Exception]]) -> list[str]:
    """What the user is told of each part whose every answer is cut off: its finished points stand, and nobody knows how many it lacks."""
    out = list[str]()
    for n, paths in enumerate(whole.paths):
        said = [one for draw in answers if isinstance(one := draw[n], str)] if paths else []
        if said and all(_read_rows(one)[1] for one in said):
            many, of = (
                max(len(_answer_rows(one) or ()) for one in said),
                f" on {', '.join(paths)}" if len(whole.paths) > 1 else "",
            )
            points = "one point is finished and stands" if many == 1 else f"{many} points are finished and stand"
            out.append(f"the model's answer{of} is cut off or broken: {points} here, there can be more")
    return out


@dataclass
class _Place:
    """One place the draws reported: its first finding, the draws that reported it, its best rank in any of them."""

    finding: Finding
    draws: set[int] = field(default_factory=set)
    rank: int = 0


def union(draws: list[list[Finding]]) -> list[Finding]:
    """One finding per place the draws report, best first: by how many draws report it, then by its best rank.

    Two findings are one place when they cite the same side of a file within ``NEAR_LINES`` lines. The place keeps its
    first finding, raised to the worst severity any draw gave it, with every draw's evidence. Its confidence rises
    with the share of draws that report it and falls with its rank, so ``Report.ranked`` keeps this order within a
    severity."""
    places: list[_Place] = []
    for d, found in enumerate(draws):
        for rank, f in enumerate(found):
            place = next((p for p in places if _same_place(p.finding, f)), None)
            if place is None:
                places.append(_Place(f, {d}, rank))
                continue
            place.draws.add(d)
            place.rank = min(place.rank, rank)
            _absorb(place.finding, f)
    places.sort(key=lambda p: (-len(p.draws), p.rank))
    share = max(1, len(draws) - 1)
    for p in places:
        p.finding.confidence += _VOTE_BONUS * (len(p.draws) - 1) / share - _RANK_STEP * min(p.rank, 10)
    return [p.finding for p in places]


def _same_place(a: Finding, b: Finding) -> bool:
    return a.path == b.path and a.side == b.side and abs((a.line or 0) - (b.line or 0)) <= NEAR_LINES


def _absorb(into: Finding, other: Finding) -> None:
    if SEVERITIES.index(other.severity) < SEVERITIES.index(into.severity):  # SEVERITIES runs worst first
        into.severity = other.severity
    seen = {(e.path, e.line) for e in into.evidence}
    into.evidence.extend(e for e in other.evidence if (e.path, e.line) not in seen)


def _anthropic_complete(prompt: str, model: str) -> str:
    from code_intel.review.backend import api_complete

    return api_complete(prompt, model)


# -- the review's issues (the default review: a model over code-intel's facts) ----------------------------------------

REVIEW_MODEL = "claude-opus-5-5"

#: Issues the review asks for at least, each with an honest confidence: a reviewer that stops at its first problem
#: misses the second. The answer lists the worst first.
FILL_TO = 5

#: What no issue is, for every reader of a change: in the same words, or one is asked for what the other must not say.
NOT_REPORTED = """Do not report: style, naming, formatting, docstrings, comments, type hints, missing tests, unused imports, logging, \
"consider adding validation / error handling" without a concrete failing input, performance without a measurable hot \
path, or anything a linter or type checker catches."""

ISSUES = """You are reviewing a code change before it merges{intro} Find the bugs this change introduces: code that \
will fail, or behaviour that is now wrong for some input, caller or state.

First, before any issue, walk the changed functions{in_head}, the riskiest first, {walk}{written}: what the callers {callers}, and its tests, pass it and rely on getting back (values, None, empty, exceptions, \
order, state left behind);{reach} what the new code returns, raises, mutates or requires differently from the old, also \
through the functions it calls, followed two or three calls down; and {broken} If checks are listed at the end of this prompt, ask them in the walk too.{unwritten} Then \
report the issues: each break the walk found, and any other problem it did not reach.

Report a problem only when all of these hold:
1. This change introduced it, or made an existing problem reachable. {old}
2. You can name what goes wrong and where: the input, caller or state that triggers it, and the wrong result (an \
exception, a wrong value, lost data, a security hole). "This might affect other code" is not an issue: name the \
affected code, or drop it.
3. A change in behaviour that callers can see (a default, an order, a precedence, a return value, an accepted input, \
an exception) is reported, naming the caller or user that sees the difference, unless the change's description says \
that difference is intended.
4. The author would fix it if told.

{not_reported} Do not stop at the first problem: report every one that passes \
the bar, each separately (one defect per issue). Then, if you have fewer than {fill}, add the next most likely \
problems in this change until you have {fill}, each with its honest confidence (it may be below 5). Report fewer \
than {fill} only if the change cannot fail in more ways.{graph}

Answer with one JSON object and nothing else{form}:
{{{walk_schema}"issues": [{{"path": "<file>", "line": <line in the new file, or the old file for removed code>, \
{symbol}"what": "<ONE sentence: the worst that goes wrong, and for which input or \
caller (an ordinary one, if there is one)>", \
{severity_key}"confidence": <0-10>, "new": <true, or false when the base already had it>, \
"evidence": [{evidence}]{fix}}}]{design_schema}}}
Confidence: 9-10 = you traced it in the code shown, with a concrete trigger; 7-8 = it needs one reasonable assumption \
about code not shown; 5-6 = plausible but unverified; below 5 = a suspicion the code shown cannot settle (report it). \
{how} {severity_ask}{design_ask} If nothing is wrong, "issues" is []."""

#: How the answer is written. "copies": the walk, and the code that is cited copied. "places", for a model that opens the files itself: the
#: walk, by every kind of input, state and order that can reach each function, and places without code, in an answer without line breaks.
#: "brief": the same walk in the model's head; of each issue the place, a sentence, how severe it is and the one other place that decides.
#: Most of the time of a review was the model writing (78 of 137 s, the middle of eight changes), and most of that no program reads.
Form = Literal["copies", "places", "brief"]
#: Which code outside the diff stands beside the question. "all": what :func:`_depends` finds. "python": :func:`_python_lines`, the list
#: that the short question was measured with.
Lines = Literal["all", "python"]
_COPY = "Copy evidence from {source}, with their paths and lines."
_WALK = (
    '"walk": [{{"symbol": "<function>", "path": "<file>", "callers": "<what callers pass and rely on>", {reaches}'
    '"now": "<what differs now, and through which callee>", "breaks": {breaks}}}], '
)
_COPIES = {
    "in_head": "",
    "written": ', and write each down in "walk"',
    "unwritten": "",
    "reach": "",
    "broken": 'which caller, invariant or stored state that difference breaks, or "nothing".',
    "form": ', "walk" first',
    "walk_schema": _WALK.format(reaches="", breaks='"<the caller, invariant or state it breaks, or nothing>"'),
    "symbol": '"symbol": "<function or class>", ',
    "evidence": '{"kind": "caller|callee|test|diff", "path": "<file>", "line": <line>, "symbol": "<name>", '
    '"text": "<the line of code or test that shows it>", "fact": "<the [id] of a listed fact that shows it, if any>"}',
    "fix": ', "fix": "<one sentence>"',
}
_PLACES = _COPIES | {
    "reach": " every kind of input, state and order that can reach it, a few words each;",
    "broken": "for each of these kinds, every way that difference breaks a caller, an invariant or stored state, one line each.",
    "form": ', all on one line without line breaks or indents, "walk" first',
    "walk_schema": _WALK.format(
        reaches='"reach": ["<one kind of input, state or order>", "<the next>"], ',
        breaks='["<one way it breaks, and which caller, invariant or state>", "<the next way>"]',
    ),
    "evidence": f"{cited.PLACE}, ...",
    "how": cited.HOW.format(source="the diff above"),
}
_BRIEF = _PLACES | {
    "in_head": " in your head",
    "written": "",
    "unwritten": " Do not write the walk down.",
    "reach": " every kind of input, state and order that can reach it;",
    "broken": "for each of these kinds, every way that difference breaks a caller, an invariant or stored state.",
    "form": ", all on one line without line breaks or indents, no walk and no fix in it",
    "walk_schema": "",
    "symbol": "",
    "evidence": cited.PLACE,
    "fix": "",
    "how": cited.HOW_ONE,
}
_FORMS: dict[Form, dict[str, str]] = {"copies": _COPIES, "places": _PLACES, "brief": _BRIEF}

#: The prompt's parts that name code-intel; the plain-model control of an evaluation gets the other column, so the two
#: arms differ in code-intel alone.
_WITH = {
    True: {
        "intro": ", with code-intel's facts about the code around it: for each changed symbol its callers (with "
        "the calling lines, also in files the diff does not touch), the tests that reach it, the graph "
        "checks' findings, and the code of callers and callees outside the diff.",
        "callers": "code-intel lists",
        "how": _COPY.format(source="code-intel's facts and the diff above"),
        "graph": " Treat the graph checks' findings as verified facts; report one only to say what it breaks, in a clearer sentence."
        " If failure requires a specific argument value at function entry, include an optional issue field "
        '"input_claim": {"parameter": "<exact name>", "condition": "none|empty|negative|zero|malformed"}. '
        "Choose one necessary condition. Omit it when uncertain.",
    },
    False: {"intro": ".", "callers": "you can find", "how": _COPY.format(source="the diff above"), "graph": ""},
}


_NO_DESIGN = {"design_schema": "", "design_ask": ""}

#: Changed functions the model walks before it lists issues: the riskiest, enough for most changes, few enough that the
#: walk stays a short part of the answer.
WALK_MAX = 8


class Asks(NamedTuple):
    """How much one question asks for."""

    walk: int | None  # changed functions at most; None: each of them
    fill: int  # issues at least
    old: str  # which problems of before the change it is to tell


OF_A_CHANGE = Asks(
    WALK_MAX,
    FILL_TO,
    'A problem the code this change touches already had is reported too, marked "new": false: it is listed apart, as a bug already there.',
)


#: How the model must use code-intel, in every prompt that has it: read its flags and facts before judging, and rest any
#: claim about code outside the diff on a code-intel result it cites. A cross-file claim that cites none is marked
#: UNVERIFIED by grounding (:func:`code_intel.review.issues.ground`).
USE_CODE_INTEL = (
    "\n\nUse code-intel, in this order. 1. Before judging, read code-intel's flags and facts in this prompt: each names "
    "code the change may break, with its proof. 2. A claim about code outside the diff (a caller, a callee, another "
    'file) must rest on code-intel: put the [id] of the fact or flag that shows it in the evidence\'s "fact", or cite '
    "the path and line code-intel showed. A claim about code outside the diff that cites no code-intel result is "
    "marked UNVERIFIED."
)


def issues_prompt(
    max_issues: int | None = None,
    facts: bool = True,
    design: bool = False,
    *,
    steps: bool = True,
    form: Form = "copies",
    asks: Asks = OF_A_CHANGE,
) -> str:
    """The review's question; ``design``: also the design decisions the change makes (:mod:`code_intel.review.design`),
    in the same answer. With code-intel (*facts*), :data:`USE_CODE_INTEL` closes it, unless *steps* is False (the
    graph tools' note says the same steps). *form*: how the answer is written (:data:`Form`); all but "copies" are without facts.
    *max_issues*: only who asks for a limit gets one; a model that is told one leaves out what does not fit, unsaid. *asks*: how much of the change it goes
    through, how many issues it is to find, and which old ones."""
    from code_intel.review import design as notes

    asked = {"design_schema": notes.SCHEMA, "design_ask": notes.ASK.format(n=notes.MAX_NOTES)}
    parts = _WITH[facts] | _FORMS[form] | (asked if design else _NO_DESIGN)
    parts |= {"severity_key": severity.KEY, "severity_ask": severity.ask(max_issues)}
    walk = "each of them" if asks.walk is None else f"at most {asks.walk}"
    text = ISSUES.format(fill=min(asks.fill, max_issues or asks.fill), walk=walk, old=asks.old, not_reported=NOT_REPORTED, **parts)
    if anchoring():
        text = text.replace(_LINE_SPEC, _ANCHORED_LINE_SPEC, 1)
    return text + USE_CODE_INTEL if facts and steps else text


#: Where an issue is placed: the default line spec of :data:`ISSUES`, and the one :func:`anchoring` asks for instead.
_LINE_SPEC = '"line": <line in the new file, or the old file for removed code>, '
_ANCHORED_LINE_SPEC = (
    '"line": <the CHANGED line, inside a diff hunk, that introduces it: in the new file, or the old file for removed '
    'code>, "bites_at": {"path": "<file>", "line": <where it goes wrong, when that is elsewhere, e.g. a caller>}, '
)


def anchoring() -> bool:
    """Whether the prompt asks for the changed line that introduces each issue and, apart, where it bites
    (``CODE_INTEL_REVIEW_ANCHOR=1``). Off by default until measured. Moving an issue placed off the change is
    :mod:`code_intel.review.anchor`, a step on the final issues after grounding and the merge of draws, not on drafts."""
    return os.environ.get("CODE_INTEL_REVIEW_ANCHOR") == "1"


def in_parts(whole: Whole, model: str) -> list[str]:
    """What the user is told of a change that no question holds: in how many parts it is read, and which file alone fills several."""
    if len(whole.parts) < 2:
        return []
    parts = sum(map(bool, whole.paths))
    beside = ", and one more reader has the diff of all their code" if parts < len(whole.paths) else ""
    out = [f"this change is long: {model} reads it in {parts} parts, each asked by itself{beside}"]
    for path in dict.fromkeys(path for paths in whole.paths for path in paths):
        if (held := sum(path in paths for paths in whole.paths)) > 1:
            mark = f"`{path} linguist-generated` in .gitattributes leaves it out"
            out.append(f"{path} alone is in {held} of them; if no person wrote it, {mark}")
    return out


@dataclass
class Drafts:
    """What the model answered, before grounding: its issues, the walk of the changed functions it wrote first (every
    draw's), and, when asked, the design decisions it names."""

    issues: list[dict[str, Any]] = field(default_factory=list)
    design: list[dict[str, Any]] = field(default_factory=list)
    walk: list[dict[str, Any]] = field(default_factory=list)
    asked: bool = True  # False: the change holds nothing that a model reads
    askings: list[int] = field(default_factory=list)  # how many of the issues each draw gave


_ANSWER_KEYS = frozenset({"verdict", "issues", "findings", "comments", "bugs", "verdicts", "walk", "wrong_at_this_commit"})


_OLD_LINE = re.compile(r'((?<!\\)"line"\s*:\s*)(b\d+)\b')


def as_json(text: str) -> str:
    """The *text* of an answer without what JSON refuses in it: an escape, and a bare ``b12``."""
    return _OLD_LINE.sub(r'\1"\2"', plain_escapes(text))


def _answer_object(text: str) -> dict[str, Any]:
    """The JSON object in *text*, prose around it allowed; {} for none. First the span from the first "{" to the last
    "}" (an answer as a whole); when that is not JSON (prose before it with a brace of its own, a note after it), each
    object that decodes from a "{", the first with an answer's key (a verdict, issues, ...) or else the first one."""
    text = plain_escapes(text)
    for said in (text, _OLD_LINE.sub(r'\1"\2"', text)):  # the second: no JSON has a bare b12
        if (data := object_of(said)) is not None:
            return data
    decoder, first = json.JSONDecoder(), None
    for start in (m.start() for m in re.finditer(r"\{", text)):
        try:
            found, _ = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            continue
        if isinstance(found, dict):
            if _ANSWER_KEYS & found.keys():
                return found
            first = first if first is not None else found
    return first or {}


def parse_walk(text: str) -> list[dict[str, Any]]:
    """The ``walk`` the model wrote before its issues: one entry per changed function it checked."""
    return [r for r in _answer_object(text).get("walk", []) or [] if isinstance(r, dict)]


def _breaks(step: dict[str, Any]) -> bool:
    """Whether a walk step names something the change breaks (not empty, not "nothing" or "none"), alone or in a list."""
    breaks = step.get("breaks")
    said = [str(b or "").strip() for b in (breaks if isinstance(breaks, list) else [breaks])]
    return any(b and not re.match(r"\W*(?:nothing|none)\b|\W*no\W*$", b, re.I) for b in said)


_LISTS = ("issues", "findings", "comments", "bugs")  # the key an answer's list of problems may have


def parse_issues(text: str) -> list[dict[str, Any]]:
    """The issues of an answer, in its order: the ``issues`` list of the first JSON object in *text* (tolerant of prose
    around it), or, for a prompt of the user's own (``--prompt-file``), a ``findings`` list or a fenced JSON list whose
    items give ``path``/``file``, ``line``/``start_line`` and ``title`` and ``body`` instead of ``what``."""
    return [_issue_row(r) for r in _answer_rows(text) or []]


def _answer_rows(text: str) -> list[dict[str, object]] | None:
    """The first list of problems in an answer, of one that is cut off those that are finished. None where there is no list, and where none of them is finished: then nobody
    knows what the model found."""
    return _read_rows(text)[0]


def _read_rows(text: str) -> tuple[list[dict[str, object]] | None, bool]:
    """:func:`_answer_rows`, and whether there can be more in the answer."""
    rows, said = _listed(text), as_json(text)
    if rows is not None and not closes_a_row(said):
        return rows, False
    said, is_all = repaired(said)
    rows = _listed(said)
    return (rows, not is_all) if rows or (is_all and rows is not None) else (None, False)


def _listed(text: str) -> list[dict[str, object]] | None:
    """The first list of problems in an answer, read by :func:`_objects`."""
    text = plain_escapes(text)
    answers: list[object] = [_answer_object(text)]
    for block in (text, *re.findall(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)):
        with contextlib.suppress(json.JSONDecodeError):
            answers.append(json.loads(block))
    for data in answers:
        for rows in [data.get(key) for key in _LISTS] if isinstance(data, dict) else [data]:
            if isinstance(rows, list):
                return _objects(rows)
    return None


def _issue_row(r: dict[str, Any]) -> dict[str, Any]:
    told = r.get("body") or r.get("description") or r.get("message") or r.get("explanation") or ""
    what = r.get("what") or ". ".join(str(x).strip().rstrip(".") for x in (r.get("title"), told) if x)
    path = str(r.get("path") or r.get("file") or r.get("filename") or "").removeprefix("b/").removeprefix("a/")
    line = r.get("line") if r.get("line") is not None else r.get("start_line", r.get("line_start"))
    old = re.fullmatch(r"\s*b(\d+)\s*", line) if isinstance(line, str) else None  # a line of the old file, as the question has it written
    return (
        r
        | {
            "what": what,
            "path": posixpath.normpath(path) if path else "",  # ``./shop/cart.py``
            "line": _int(old[1] if old else line),
            "fix": r.get("fix") or r.get("suggestion") or "",
        }
        | ({"side": "LEFT"} if old else {})
    )


def unseen_files(repo: Path, report: Report) -> str:
    """The head text, numbered, of each changed file the head graph lacks (``stats["not_in_graph"]``, a path rule's
    files aside), so the model reviews it from its diff and its text: code-intel has no graph context for it. At most
    :data:`UNSEEN_FILES` files and :data:`UNSEEN_CHARS` characters; a file past them is named, to read in the diff."""
    paths = [str(f["path"]) for f in report.stats.get("not_in_graph", []) if f.get("side") == "head" and not f.get("deliberate")]
    files = working_files(repo) if paths and report.head_sha == WORKTREE else frozenset()
    out: list[str] = []
    left = UNSEEN_CHARS
    for n, path in enumerate(paths):
        if n >= UNSEEN_FILES or left <= 0:
            out.append(f"Not shown here (read them in the diff): {', '.join(paths[n:])}")
            break
        if report.head_sha == WORKTREE:
            data = read_listed(repo, path, files)
            if data is None:
                continue
            text = data.decode(errors="replace")
        else:
            text = read_text(repo, report.head_sha, path) or ""
        lines = as_lines(text)
        numbered, used = [], 0
        for k, line in enumerate(lines, 1):
            row = f"{k:5}  {line}"
            if used + len(row) > left:
                numbered.append(f"… lines {k}-{len(lines)} not shown (read them in the diff)")
                break
            numbered.append(row)
            used += len(row) + 1
        left -= used
        fence = fence_for(text)
        out.append(f"### {path} (head, {len(lines)} lines)\n{fence}\n" + "\n".join(numbered) + f"\n{fence}")
    return "\n\n".join(out)


def fill_template(
    template: str,
    *,
    diff: str,
    evidence: str,
    base: str,
    head: str,
    description: str = "",
    reach: str = "",
    review_context: str = "",
) -> str:
    """A prompt of the user's own (``--prompt-file``): its ``{diff}``, ``{evidence}``, ``{reach}``,
    ``{review_context}``, ``{base}``, ``{head}`` and ``{description}`` filled in, and nothing else touched (JSON braces
    stay). Without ``{review_context}``, code-intel's review_context answer goes before the text, so no draw reviews
    without it; without ``{evidence}``, code-intel's evidence block follows the text, and without ``{reach}``, the code
    the diff does not show (callers one hop up, callees two down) follows that."""
    values = {
        "diff": diff,
        "evidence": evidence,
        "reach": reach,
        "review_context": review_context,
        "base": base,
        "head": head,
        "description": description,
    }
    # one pass over the template alone: a value put in (code, a diff) is never searched for the next name, so code
    # that writes ``{head}`` or ``{base}`` reaches the model as it is in the repository
    out = re.sub(r"\{(" + "|".join(values) + r")\}", lambda m: values[m[1]], template)
    if review_context and "{review_context}" not in template:
        out = review_context.rstrip() + "\n\n" + out
    tail = [text for name, text in (("evidence", evidence), ("reach", reach)) if text and "{" + name + "}" not in template]
    return "\n\n".join([out.rstrip(), *tail]) + "\n" if tail else out


def review_context_block(report: Report) -> tuple[str, int]:
    """code-intel's review_context answer for *report*, the page the review_context tool gives first: every flag it
    raises on the change, ranked, with its proof and code. Every prompt with code-intel carries it above the diff, so a
    draw cannot review without code-intel's context, whether it calls a tool or not. Returns the text and its number of
    flags. A failure is raised, never answered with an empty block: a review that cannot show it does not run."""
    from code_intel.review import review_context

    ctx = review_context.build(report, tokens=review_context.DEFAULT_TOKENS)
    return review_context.markdown(ctx), len(ctx["flags"])


def issues_pass(
    repo: Path,
    report: Report,
    complete: Callable[[str, str], str],
    *,
    model: str = REVIEW_MODEL,
    reach: str = "",
    max_issues: int | None = None,
    draws: int = 1,
    facts: bool = True,
    design: bool = False,
    checks: str = "",
    template: str | None = None,
    description: str = "",
    log: Callable[[str], None] = lambda _m: None,
    graph_tools: bool = False,
    form: Form = "copies",
    lines: Lines = "all",
    opens_files: bool = False,
    say: Callable[[str], None] = lambda _m: None,
) -> Drafts:
    """The model's issues over the diff and code-intel's facts (``facts=False``: the diff alone, the plain-model
    control): every draw's. ``design`` (with facts): also every draw's
    design notes. *checks*: the routed review skills (:func:`code_intel.review.skills.section`); the plain control gets
    none. *graph_tools*: the model has code-intel's graph as tools, and the backend's note
    (:data:`code_intel.review.graph_tools.GRAPH_NOTE`) gives it the steps of :data:`USE_CODE_INTEL`, so the prompt
    leaves them out: one set of steps. *form*: how the answer is written (:data:`Form`); the code of a place, and a name that it does not
    say, are put beside it here (:mod:`code_intel.review.cited`). *lines*: which code outside the diff stands in it (:data:`Lines`). Grounding and severity come after (:mod:`code_intel.review.issues`).
    A change that is longer than the model holds is asked about in parts (:mod:`code_intel.review.whole`); *say* tells the user, and
    *opens_files* is for a model that can read the repository: a part tells it so."""
    from code_intel.review.design import parse_design

    if facts and report.context is None:
        return Drafts()
    design = design and facts
    timings = report.stats.setdefault("timings", {})
    start = time.perf_counter()
    if facts:
        diff, context = together(
            lambda: diff_text(repo, report.base_sha, report.head_sha), lambda: pack_context(report, report.context, design=design)
        )
    else:
        diff, context = diff_text(repo, report.base_sha, report.head_sha), None
    report.change = diff
    whole = split(repo, report.head_sha, diff, room(model), opens_files)
    if not whole.parts:
        _say_unread(report, whole, [])
        return Drafts(asked=False)
    for line in in_parts(whole, model):
        say(line)
    # code-intel's review_context answer, in every prompt with code-intel (the plain control gets none)
    flags, flag_count = review_context_block(report) if facts else ("", 0)
    # the changed files the graph lacks, whole: what the model reviews them from (the plain control: the diff alone)
    unseen = unseen_files(repo, report) if facts else ""
    if template is not None:  # the user's own prompt, with code-intel's evidence block (--prompt-file)
        from code_intel.review.facts import evidence_block

        evidence = evidence_block(report, tools=True) if facts else ""

        def question(part: str, others: str) -> str:
            text = fill_template(
                template,
                diff=part,
                evidence=evidence,
                base=report.base_sha,
                head=report.head_sha,
                description=description,
                reach=reach if facts else "",
                review_context=flags,
            ) + (USE_CODE_INTEL if facts and not graph_tools else "")
            text += f"\n\n## {UNSEEN_HEADING}\n{UNSEEN_NOTE}\n\n{unseen}\n" if unseen else ""
            return f"{text}\n\n{others}\n" if others else text

    else:

        def question(part: str, others: str) -> str:
            return build_prompt(
                part,
                context,
                reach=reach if facts else "",
                instructions=issues_prompt(max_issues, facts, design, steps=not graph_tools, form=form),
                depends=(_python_lines if lines == "python" else _depends)(repo, report, part),
                checks=checks if facts else "",
                flags=flags,
                unseen=unseen,
                others=others,
            )

    prompts = [question(part, others) for part, others in zip(whole.parts, whole.others, strict=True)]
    log(f"model review: {sum(map(len, prompts))} chars in {len(prompts)} part(s) to {model}, {draws} draw(s)")
    # proof every draw had code-intel's context in its prompt, tool calls or not: an evaluation scores a draw only
    # when "injected" is true or the draw is the plain control
    report.stats["code_intel_context"] = {
        "injected": bool(flags),
        "plain": not facts,
        "flags": flag_count,
        "chars": len(flags),
        "sha256": hashlib.sha256(flags.encode()).hexdigest() if flags else "",
    }
    # proof the model got code-intel's evidence: how many facts the prompt carried, and its size
    docs = sum(f.kind == "doc" for f in report.facts) if facts else 0  # the project's docs: counted apart from code facts
    sent: dict[str, Any] = {
        "chars": sum(map(len, prompts)),
        "parts": len(prompts),
        "facts": len(report.facts) - docs if facts else 0,
        "docs": docs,
        "draws": draws,
        "unseen_chars": len(unseen),
    }
    if template is not None:  # which prompt went out, so a run can be matched to another harness's prompt
        sent["sha256"] = hashlib.sha256("".join(prompts).encode()).hexdigest()
    report.stats["model_prompt"] = sent
    out, lines_of = Drafts(), cited.sides(report, repo) if form != "copies" else None
    walked: list[list[str]] = []
    timings["prompt_s"] = time.perf_counter() - start
    start = time.perf_counter()
    try:
        answers, lost = _ask(_readable(complete, _answer_rows), prompts, model, draws)
    finally:
        timings["model_s"] = time.perf_counter() - start
    if lost:
        why = "; ".join(dict.fromkeys(f"{type(error).__name__}: {error}"[:200] for error in lost))
        asked = draws * len(prompts)
        report.notes.insert(0, f"{len(lost)} of {asked} answers did not come, so some problems may be missing here ({why})")
    _say_unread(report, whole, answers)
    for draw in answers:
        steps: list[dict[str, Any]] = []
        told: list[list[dict[str, Any]]] = []
        for answer in (a for a in draw if isinstance(a, str)):
            told.append([cited.placed(c, lines_of) if lines_of else c for c in parse_issues(answer)])
            out.design += parse_design(answer) if design else []
            steps += parse_walk(answer)
        # each part of the change lists its worst problem first: the first of every part, then the second of every part. Two parts can say
        # the same in the same words. Whatever differs stands by itself: that one is old and one new, say, nobody has looked at yet
        mine: dict[tuple[object, ...], dict[str, Any]] = {}
        for c in (c for claims in itertools.zip_longest(*told) for c in claims if c is not None):
            mine.setdefault((c["path"], c["line"], c["what"], severity.said(c.get("severity")), c.get("new") is False), c)
        out.issues += cited.named(repo, report, list(mine.values())) if form == "brief" else mine.values()
        out.askings.append(len(mine))
        out.walk += steps
        walked.append([f"{w.get('path', '')}:{w.get('symbol', '')}" + ("!" if _breaks(w) else "") for w in steps])
    # proof the model walked the changed functions before its issues: per draw, the places it walked (a "!" where it
    # named a break), so a run shows whether the walk reached a given function without a judge
    report.stats["model_walk"] = {
        "functions": [len(d) for d in walked],
        "breaks": sum(_breaks(w) for w in out.walk),
        "walked": walked,
    }
    return out


DEPENDS_CAP = 40  # entries in the prefetched list: the nearest callers of a large change, few enough to read them all
DEPENDS_ROOM = 160 * DEPENDS_CAP  # characters of the list that a text search gives, whose lines are not cut
GREP_NOTE = (
    "CODE OUTSIDE THE DIFF THAT DEPENDS ON THIS CHANGE (git grep: every other line that names {names}, which the diff "
    "changes, but for comments and imports; something else can have the same name). For each listed caller, check it still "
    "holds under the new behaviour."
)
NO_ROOM = "The diff also changes {names}: there is no room here for the lines that name them. Search for the uses that matter."
#: What stood above the list of :func:`_python_lines` when the short question was measured, and which names it looks for.
PYTHON_NOTE = (
    "CODE OUTSIDE THE DIFF THAT DEPENDS ON THIS CHANGE (git grep: lines that name a function the diff "
    "changes). For each listed caller, check it still holds under the new behaviour."
)
_DEF = re.compile(r"^[+-]?\s*(?:async\s+)?def\s+(\w+)|^@@.*@@.*\bdef\s+(\w+)", re.MULTILINE)


def _depends(repo: Path, report: Report, diff: str) -> str:
    """What depends on the change, prefetched for the model: from code-intel's graph, or, for the plain-model control
    (no graph), from git grep, so the two arms get the same kind of list and differ in where it comes from."""
    from code_intel.review.facts import evidence_block

    if report.context is not None:
        return evidence_block(report, cap=DEPENDS_CAP, tools=False)  # one call: the model cannot open files
    outside = lines_that_name(repo, parse_unified(diff, report.base_sha, report.head_sha), DEPENDS_ROOM)
    listed = [GREP_NOTE.format(names=", ".join(f"`{name}`" for name in outside.names)), *outside.rows] if outside.rows else []
    more = ", ".join(f"`{name}` ({count} lines)" for name, count in outside.no_room.items())
    return "\n".join([*([NO_ROOM.format(names=more)] if more else []), *listed])


def _python_lines(repo: Path, report: Report, diff: str) -> str:
    """The lines of Python files that name a function which *diff* changes, the first :data:`DEPENDS_CAP` of them; "" when there is none.
    The question of ``--quick`` was measured with these words and this list."""
    names = sorted({a or b for a, b in _DEF.findall(diff)} - {""})
    found = lines_naming(repo, report.head_sha, names, "*.py")  # one search for all: each one reads every file
    programs = lines_in_programs(repo, report.head_sha, names, ".py")
    rows = [
        f"- {path}:{line}: {text.strip()[:160]}"
        for name in names
        for path, lines in sorted((found.get(name, {}) | programs.get(name, {})).items())
        for line, text in lines.items()
        if not re.match(rf"\s*(async\s+)?def\s+{re.escape(name)}\b", text)
    ][:DEPENDS_CAP]
    return f"{PYTHON_NOTE}\n" + "\n".join(rows) if rows else ""


def _int(v: Any) -> int | None:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None
