"""The review's answer, ISSUES first: each with a severity, a place, one sentence, code-intel's evidence and a fix.

Two things are said of each issue. Its *severity* is how bad it is for those who use the code
(:mod:`code_intel.review.severity`), and the worst stand first. Its *proof* is how well it is shown:

A model reviews the change over code-intel's facts; the graph checks are evidence, not the review. Each model claim
is grounded first: one whose place, symbol or caller the graph contradicts moves to NOTES as "not grounded (<reason>)"
and is counted; nothing is dropped unseen, and a name the graph cannot know (outside the repository, or in cut-off
text) is unknown, not wrong. Then the EVIDENCE decides the proof, never the model's own score:

- blocker: code-intel PROVED it. The claim cites a proved fact (:mod:`code_intel.review.facts`: a test that passes
  at the base and fails at the head, a call that no longer binds), or a graph rule in ``PROVEN_RULES`` fired (a rule
  joins only with a measured precision of 0.9 or more on DEV, over 20 or more findings).
- major: a graph error from a rule not yet measured, or a model claim that cites a code-intel fact (a caller or callee
  to depth 2, or a test that reaches the change).
- minor: any other claim that survives grounding.
- pre-existing: a claim away from the change that names no changed symbol, or one the other family found the base
  already had. Never a blocker, never dropped: it is listed apart, under BUGS ALREADY THERE (a real defect no one
  caught is worth fixing).

Graph warnings and notes go to the model as candidates. Without a model (``--no-model``, for CI), the graph's errors
and warnings are the issues.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, replace
from pathlib import PurePosixPath
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from code_intel.review.checks import qual_of
from code_intel.review.linemap import parse_unified
from code_intel.review.reach import changed_symbols, walk
from code_intel.review.severity import SEVERITIES, UNGRADED, of_rule, said, worst_first
from code_intel.review.verify import Verifier, claim_of

if TYPE_CHECKING:
    from code_intel.review.accepted import Accepted
    from code_intel.review.already_there import Candidate
    from code_intel.review.checks import Context
    from code_intel.review.crosscheck import Checked
    from code_intel.review.design import DesignNote
    from code_intel.review.linemap import Diff
    from code_intel.review.model import Finding, Report

PROOFS = ("blocker", "major", "minor", "pre-existing")
#: The proof of an issue that nobody looked at: the graph decides one, and this review did not ask it (:func:`as_said`).
UNRANKED = "unranked"
OLDER = "It was so before this change."

#: Graph rules whose findings are proof, and why. A rule joins with a measured DEV precision >= 0.9 over n >= 20.
PROVEN_RULES: dict[str, str] = {
    "test-regression": "a test that reaches the change passes at the base and fails at the head",
}
DEPTH = 2  # callers and callees this many hops from a changed symbol count as code-intel facts
# verify's reasons for a place that is about the change: on it, inside a changed symbol, in a caller or callee of it,
# or in a test that names it. Anything else is away from the change.
_ABOUT_CHANGE = ("on a changed line", "from a changed line", "inside changed", "of the change", "names changed")
_EACH_NOTED = 5  # names of which a check says the same: up to so many have a note each, more have one together
SAME_PLACE = 2  # lines: a model claim this close to a graph issue in one file is about the same thing


#: With :meth:`Answer.flags_last`, how many of code-intel's own findings stay among the ranked issues.
FLAGS_KEPT = 1


@dataclass
class Cite:
    """One piece of an issue's evidence, and what code-intel knows of it (``fact`` empty: nothing)."""

    kind: str  # caller | callee | test | check | diff
    text: str
    path: str = ""
    line: int | None = None
    symbol: str = ""
    fact: str = ""
    proof: bool = False  # the fact is proved (a test run, a call that no longer binds): what makes an issue a blocker
    side: str = ""  # "LEFT": the line is the base's; "" the head's, as for an issue


@dataclass
class Issue:
    proof: str
    path: str
    line: int | None
    what: str  # ONE sentence: what goes wrong, for which input or caller
    evidence: list[Cite] = field(default_factory=list)
    fix: str = ""
    symbol: str = ""
    source: str = "model"  # model | graph | model+graph
    why: str = ""  # why this proof
    confidence: int | None = None  # the model's own 0-10 (None: a graph finding); it orders issues, never sets the proof
    side: str = ""  # "LEFT": the line is the base's (code the change deleted); "" the head's
    fix_at: list[str] = field(default_factory=list)  # "path:line" where the fix goes, when a detector proves it
    severity: str = UNGRADED
    severity_why: str = ""  # half a sentence: what a person sees, and who brings it about
    how: str = ""  # how it comes about, from the input to the wrong result: asked for after the search (code_intel.review.after)
    also: list[str] = field(default_factory=list)  # what another answer says of the same failure, with its place and its grade
    asking: int = field(default=0, repr=False, compare=False)  # which of several answers named it
    #: the author's words that say that this is wanted, as the reader copied them: a review takes it out only where they stand (code_intel.review.on_purpose)
    meant: str = field(default="", repr=False, compare=False)
    parts: list[Issue] = field(default_factory=list, repr=False, compare=False)  # of one that several are (:func:`as_one`): each as it was

    author_says: str = ""  # what the author says of it elsewhere in the change, with its place (code_intel.review.author_rules)
    input_claim: object = field(default=None, repr=False, compare=False)

    @property
    def older(self) -> bool:
        """Whether the base already had it, as code-intel, the checker or the reviewer says."""
        return self.proof == "pre-existing" or self.why == OLDER

    def to_dict(self) -> dict[str, Any]:
        row = asdict(self)
        row.pop("asking")
        row.pop("meant")
        row.pop("parts")
        if self.input_claim is None:
            row.pop("input_claim")
        if not self.side:
            row.pop("side")  # the head's line, as every issue had before
        for cite in row["evidence"]:
            if not cite["side"]:
                cite.pop("side")
        for name in ("fix_at", "also", "how", "author_says"):
            if not row[name]:
                row.pop(name)
        if self.older:
            row["older"] = True
        return row


@dataclass
class Answer:
    """The review's three sections (the change's issues, the bugs already there, the design notes), the notes, what
    the model claimed, what the grounding dropped and what the other family disputed."""

    issues: list[Issue] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    model: str = ""  # "" when no model ran (code-intel's checks alone)
    by_facts: bool = True  # the question had code-intel's facts, where the report has a graph
    claims: int = 0
    dropped: Counter[str] = field(default_factory=Counter)
    checked_by: str = ""  # the other family's model that confirmed the issues (stage 4), "" when none did
    rejected: int = 0  # candidates the other family said no to: kept, marked DISPUTED, ranked after the others
    unverified: int = 0  # candidates kept without a verdict
    unchecked: str = ""  # why stage 4 did not run, when a model review ran without it
    repeats: int = 0  # claims that report the failure of another one, as the checker says: shown as one, with the words of both
    pre_existing: list[Issue] = field(default_factory=list)  # BUGS ALREADY THERE: real, not from this change
    too_large: list[str] = field(default_factory=list)  # which of the report's problems are that the change is too large for one review
    unreachable: int = 0  # issues no listed call site can reach (kept, minor, last)
    design: list[DesignNote] = field(default_factory=list)  # with --docs-context: the decisions the change makes
    repeated_code: list[Candidate] = field(default_factory=list)
    graph_flags: list[Issue] = field(default_factory=list)  # with flags_last: code-intel's findings past the first, unranked
    accepted: list[Accepted] = field(default_factory=list)  # left out: the author names and accepts it (code_intel.review.accepted)
    meant: list[Accepted] = field(default_factory=list)  # left out as well, by the change itself or its pull request: --fail-on counts it
    unanswered: list[Issue] = field(default_factory=list)  # code-intel is certain of it, the agent said nothing of it: --fail-on counts it
    pull_request: int = 0  # whose text said so, when it was read by itself: then what is left out still counts for --fail-on
    read: str = "whole"  # how much of the change was read: "part" when the report has a problem, "none" when no model was asked, "nobody" when the one that was asked gave no answer

    @property
    def left_out(self) -> list[Accepted]:
        """What is no issue here because the author wants it: listed with their words, whether a gate counts it or not."""
        return [*self.accepted, *self.meant]

    def counts(self) -> dict[str, int]:
        c = Counter(i.severity for i in self.issues)
        return {s: c[s] for s in SEVERITIES if s != UNGRADED or c[s]}

    def proof_counts(self) -> dict[str, int]:
        c = Counter(i.proof for i in self.issues)
        return {s: c[s] for s in (*PROOFS[:3], *([UNRANKED] if c[UNRANKED] else []))}

    def headline(self) -> str:
        """The line a reader sees first: how many issues of each severity, or plainly that there are none. What nobody read is
        never called free of issues."""
        found = len(self.issues)
        short = f"; {len(self.left_out)} left out, which the author names and accepts" if self.left_out else ""
        short += "; the review is incomplete" if self.read == "part" else ""
        if self.read == "nobody":
            return "This change has no review"
        if not found and self.read == "none":
            return "Nothing was reviewed"
        if not found:
            return f"No issues {'left' if self.left_out else 'found'}{' in what was read' if self.read == 'part' else ''}{short}"
        return f"{found} issue{'s' * (found != 1)}: " + ", ".join(f"{n} {severity}" for severity, n in self.counts().items()) + short

    def verdict(self) -> str:
        c = self.counts()
        if self.read in ("part", "nobody"):
            return "incomplete"  # as Report.verdict: before any count
        if self.read == "none" and not self.issues:
            return "not-reviewed"
        return "changes-requested" if c["high"] or c["medium"] else "needs-attention" if self.issues else "no-issues"

    def worst_first(self) -> None:
        self.issues, self.pre_existing = worst_first(self.issues), worst_first(self.pre_existing)

    def checked(self, done: Checked) -> None:
        """Stage 4's outcome: every issue kept, the disputed and the unreachable after the others, and the ones the
        base already had among the bugs already there; when the check could not run, every issue kept and marked
        unverified, with a note that says so first."""
        self.issues, self.checked_by, self.unchecked = done.kept, done.by, done.error
        self.rejected, self.unverified, self.notes = done.rejected, done.unverified, self.notes + done.notes
        self.repeats += done.repeats
        self.pre_existing, self.unreachable = self.pre_existing + done.pre_existing, done.unreachable
        error = done.error
        if error:
            self.notes.insert(0, f"UNVERIFIED: the second model family did not check these issues ({error})")

    def flags_last(self, keep: int = FLAGS_KEPT) -> None:
        """Rank code-intel's own unproven findings (:func:`is_flag`) after every model issue, in their
        order, and keep at most *keep* of them among the ranked issues; the rest go to ``graph_flags``, a section no
        reader ranks or scores. A proven one (a blocker with code-intel's proof) keeps its place: it is code-intel's
        strongest evidence. The last step of a review, after stage 4 (which reorders the issues): a review with few
        model issues then never fills its first lines with check findings."""
        flags = [i for i in self.issues if is_flag(i)]
        self.issues = [i for i in self.issues if not is_flag(i)] + flags[:keep]
        self.graph_flags = flags[keep:] + self.graph_flags

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict(),
            "headline": self.headline(),
            "issues": [i.to_dict() for i in self.issues],
            "notes": self.notes,
            "counts": self.counts(),
            "proof_counts": self.proof_counts(),
            "model": self.model,
            "claims": self.claims,
            "dropped": dict(self.dropped),
            "checked_by": self.checked_by,
            "rejected": self.rejected,
            "unverified": self.unverified,
            "unchecked": self.unchecked,
            "repeats": self.repeats,
            "pre_existing": [i.to_dict() for i in self.pre_existing],
            "unreachable": self.unreachable,
            "design": [d.to_dict() for d in self.design],
            "graph_flags": [i.to_dict() for i in self.graph_flags],
            "accepted": [a.to_dict() for a in self.left_out],
            "pull_request": self.pull_request or None,
            **({"repeated_code": [pair.to_dict() for pair in self.repeated_code]} if self.repeated_code else {}),
        }


def answer(
    report: Report,
    claims: list[dict[str, Any]] | None = None,
    model: str = "",
    plain: bool = False,
    diff: Diff | None = None,
    design: list[dict[str, Any]] | None = None,
) -> Answer:
    """The review's answer. *claims* are the model's issues (``None``: no model ran, the graph's checks alone).
    ``plain``: the plain-model control of an evaluation, the claims as the model gave them, with no graph. A claim
    away from the change (pre-existing) goes to the bugs already there: not this change's issue, still reported. *design*: the design notes the
    model named, grounded by :func:`code_intel.review.design.ground_design`."""
    if plain:
        return _plain_answer(report, claims or [], model, diff)
    issues, notes = from_graph(report, with_model=claims is not None)
    out = Answer(notes=text_only(report) + notes + list(report.notes), model=model, read=_read(report))
    if claims is not None and report.context is not None:
        trail: list[dict[str, Any]] = []
        found, unfound, out.dropped = ground(claims, report, trail)
        report.stats["pre_gate_issues"] = [_pre_gate(raw, verdict) for raw, verdict in zip(claims, trail, strict=True)]
        out.claims, out.notes = len(claims), out.notes + list(dict.fromkeys(unfound))  # two answers can say it in the same words
        issues += _once(found, out)
    issues += fix_here(issues, report)
    if design is not None and report.context is not None:
        from code_intel.review.design import ground_design

        out.design, unfound = ground_design(design, report)
        out.notes += unfound
    out.issues, out.pre_existing = _ranked(issues)
    return out


def as_said(report: Report, claims: list[dict[str, object]], model: str) -> Answer:
    """Every claim of a model that read the repository itself: none is proven, moved or left out. One the model calls older than
    the change says so, but not on a line that the change writes."""
    issues, wrote = [_plain(raw) for raw in claims], _Wrote(parse_unified(report.change))
    for issue, raw in zip(issues, claims, strict=True):
        issue.proof, issue.why = UNRANKED, OLDER if raw.get("new") is False and not wrote.the_line_of(issue) else ""
    return Answer(issues=issues, notes=list(report.notes), model=model, by_facts=False, claims=len(claims), read=_read(report))


class _Wrote:
    """The lines that a *diff* writes itself. One that stood whole in what it takes away is only moved, and an edit that has the same text on other lines is only laid
    out anew: there the reader's word counts that a fault is older."""

    def __init__(self, diff: Diff | None) -> None:
        files = diff.files if diff is not None else []
        gone = {_bare(text) for f in files for hunk in f.hunks for text in hunk.removed.values()}
        self._lines = {
            (f.new_path, n)
            for f in files
            for hunk in f.hunks
            for was, now in hunk.edits()
            if _bare(*was) != _bare(*now.values())
            for n, text in now.items()
            if _bare(text) not in gone
        }

    def the_line_of(self, issue: Issue) -> bool:
        return not issue.side and (issue.path, issue.line) in self._lines


def _bare(*lines: str) -> str:
    """Without what another layout alters: blanks, and the comma before a bracket that closes or at the end."""
    return re.sub(r",(?=[)\]}]|$)", "", "".join("".join(lines).split()))


def _read(report: Report) -> str:
    return "part" if report.problems else "whole"


def _plain_answer(report: Report, claims: list[dict[str, Any]], model: str, diff: Diff | None) -> Answer:
    """The plain control's answer: the diff-only part of grounding (on a changed line, or near one) and nothing of the
    graph, so the two arms differ by code-intel alone. A claim away from the diff is a note, as in the review."""
    out, wrote = Answer(notes=list(report.notes), model=model, claims=len(claims), read=_read(report)), _Wrote(diff)
    for raw in claims:
        issue = _plain(raw)
        if raw.get("new") is False and not wrote.the_line_of(issue):
            issue.proof, issue.why = "pre-existing", OLDER
        if diff is None or _on_diff(diff, issue.path, issue.line):
            out.issues.append(issue)
        else:
            out.dropped["not on or near a changed line"] += 1
            out.notes.append(f"not on the change (diff only): {issue.what} ({_place(issue)})")
    kept = _once(out.issues, out)
    out.issues, out.pre_existing = [i for i in kept if not i.older], [i for i in kept if i.older]
    return out


def _once(issues: list[Issue], out: Answer) -> list[Issue]:
    """What two answers say in the same words of the same place, once: that much needs no checker."""
    said: dict[tuple[str, int | None, str, bool, str], Issue] = {}
    for issue in issues:
        key = (issue.path, issue.line, issue.side, issue.older, issue.what)
        out.repeats += key in said
        said[key] = as_one(said[key], issue) if key in said else issue
    return list(said.values())


def as_one(first: Issue, other: Issue) -> Issue:
    """Two that report one failure, as the checker says, shown as one: in the words, with the grade and at the place of the graver, of two
    alike of the better proven, then of the *first*. What the other one says stands in it as well, since either can name a case that the
    other does not; so does its evidence. The better proof stays."""
    parts = [part for one in (first, other) for part in one.parts or [replace(one, evidence=[*one.evidence], also=[*one.also])]]
    shown, aside = (other, first) if _worst(other) < _worst(first) else (first, other)
    shown.parts = parts
    fix = f"; fix: {aside.fix}" if aside.fix and shown.fix and aside.fix != shown.fix else ""
    if fix or (aside.what, _place(aside)) != (shown.what, _place(shown)):
        shown.also.append(f"{aside.what} ({_place(aside)}, {aside.severity}{fix})")
    shown.also += aside.also
    shown.evidence += [c for c in aside.evidence if c not in shown.evidence]
    if _shown_by(aside) < _shown_by(shown):
        shown.proof, shown.why = aside.proof, aside.why
    shown.fix, shown.how = shown.fix or aside.fix, shown.how or aside.how
    shown.meant = aside.meant and shown.meant  # who of the two names it without such words says that it is an issue
    shown.source = shown.source if shown.source == aside.source else "model+graph"
    return shown


def _worst(i: Issue) -> tuple[int, int]:
    return SEVERITIES.index(i.severity), _shown_by(i)


def _shown_by(i: Issue) -> int:
    """How well it is proven, the best first; one that nobody looked at comes last."""
    return PROOFS.index(i.proof) if i.proof in PROOFS else len(PROOFS)


def _on_diff(diff: Diff, path: str, line: int | None) -> bool:
    """*path*:*line* is on a changed line or within ``SAME_PLACE + 1`` lines of one, at either side."""
    f = diff.by_new().get(path) or diff.by_old().get(path)
    if f is None:
        return False
    if line is None:
        return True
    near = range(line - SAME_PLACE - 1, line + SAME_PLACE + 2)
    return any(n in h.added or n in h.removed for h in f.hunks for n in near)


def _ranked(issues: list[Issue]) -> tuple[list[Issue], list[Issue]]:
    """The change's issues, most severe first, and the pre-existing ones apart (the bugs already there)."""
    mine = [i for i in issues if i.proof != "pre-existing"]
    early = [i for i in issues if i.proof == "pre-existing"]
    return sorted(mine, key=_rank), early


def _rank(i: Issue) -> tuple[int, int, str, int]:
    """Best proven first; within that, the model's most certain first; a graph finding
    (no confidence) counts as certain."""
    return PROOFS.index(i.proof), -(10 if i.confidence is None else i.confidence), i.path, i.line or 0


def _place(i: Issue) -> str:
    return f"{i.path}:{i.line}" if i.line else i.path


def text_only(report: Report) -> list[str]:
    """The notice for a change with no code symbol in it: the graph checks have nothing to look at. Not when a changed
    file is missing from a graph: its symbols are unknown, not absent (:attr:`Report.not_in_graph` says so)."""
    if (
        report.files
        and not report.changed
        and report.context is not None
        and not report.not_in_graph
        and not report.context.ts_described_field_leads
    ):
        return ["text-only change: no code symbol changed, so the graph checks do not apply"]
    return []


def from_graph(report: Report, *, with_model: bool, every_place: bool = False) -> tuple[list[Issue], list[str]]:
    """The graph findings as issues (errors; warnings too without a model) and the rest as notes: one for each, and one for all where
    the same is said of many names, with the options that show each."""
    issues, rest = [], []
    ranked = report.ranked()
    for f in ranked:
        if f.source != "graph":
            continue
        if f.severity == "error" or (f.severity == "warning" and not with_model):
            issues.append(_graph_issue(f, None if every_place else 4))
        else:
            rest.append(f)
    alike: dict[str, list[Finding]] = defaultdict(list)
    for f in rest:
        alike[_said_of_a_name(f)].append(f)
    notes = []
    for f in rest:
        same = alike[said := _said_of_a_name(f)]
        if len(same) <= _EACH_NOTED or said == f.title:
            notes.append(f"{f.title} ({f.path}:{f.line})" if f.line else f.title)
        elif f is same[0]:
            first = ", ".join(f"{s.title.removesuffix(said).strip()} ({s.path}:{s.line})" for s in same[:3])
            each = f"all of them: --format json --max-findings {len(ranked)}"
            notes.append(f"each of {len(same)} names {said}: {first} and {len(same) - 3} more ({each})")
    if not with_model and report.context is not None:
        notes.extend(f"{path}:{line} may still use `{qual_of(sid)}`" for sid, path, line in report.context.ts_described_field_leads)
        if omitted := report.context.omitted_ts_described_field_leads:
            words = "use has" if omitted == 1 else "uses have"
            notes.append(f"{omitted} more described TypeScript field {words} an unverified type.")
    return issues, notes


def _said_of_a_name(f: Finding) -> str:
    """The title without the name that it begins with."""
    return re.sub(r"^`[^`]*` ", "", f.title)


def is_flag(i: Issue) -> bool:
    """A finding of code-intel's own checks with no proof behind it: a flag, not a proven bug. Proof is structured, not
    worded: :func:`_graph_issue` makes a finding of a :data:`PROVEN_RULES` rule a blocker and any other a major, and a
    fix site keeps its finding's severity. One predicate, for :meth:`Answer.flags_last` and for any re-ranking that
    measures it."""
    return i.source == "graph" and i.proof != "blocker"


def check_issues(report: Report) -> list[Issue]:
    """Each of code-intel's check findings on a changed line (:func:`code_intel.review.facts.on_changed_lines`) as an
    issue, as the review would raise it: the review JSON's ``check_issues`` with ``CODE_INTEL_REVIEW_CHECK_FACTS=1``,
    whether or not it ranked among the issues (``--flags-last`` keeps one unproven check there)."""
    from code_intel.review.facts import on_changed_lines

    return [_graph_issue(f) for f in on_changed_lines(report.context, report.findings)]


def _graph_issue(f: Finding, most: int | None = 4) -> Issue:
    """*most*: so many of its places are cited, all of them with None."""
    new_test = bool(f.facts.get("new_test"))  # it never ran at the base, so its failure is no proof of a regression
    proof = None if new_test else PROVEN_RULES.get(f.rule)
    cites = [Cite("check", e.note, e.path, e.line, fact=e.fact or f.rule) for e in f.evidence[:most]]
    why = (
        f"proved by code-intel: {proof}"
        if proof
        else "the change adds it, so it has no run at the base to compare with"
        if new_test
        else f"code-intel rule {f.rule}; its precision is not measured yet"
    )
    issue = Issue(
        "blocker" if proof else "major", f.path, f.line, f.title, cites, f.suggestion, qual_of(f.symbol) if f.symbol else "", "graph", why
    )
    issue.severity, issue.severity_why = of_rule(f.rule)
    issue.fix_at = [f"{e.path}:{e.line}" for e in f.evidence if e.line and not e.in_diff and e.note.startswith("ImportError")]
    issue.side = "LEFT" if f.side == "LEFT" else ""  # a finding on removed code keeps its base line as a base line
    return issue


def fix_here(issues: list[Issue], report: Report) -> list[Issue]:
    """Where each issue's fix goes, as issues of their own: each ``fix_at`` site outside the change that no issue
    already holds (within ``SAME_PLACE`` lines). A review comment on the change says what breaks; this one, at the
    importer a removal breaks or the docstring a list now validates, says where to change it."""
    ctx = report.context
    held = [(i.path, i.line or 0) for i in issues if i.side != "LEFT"]  # a fix site is a head line: base lines hold none
    out: list[Issue] = []
    for issue in issues:
        for site in issue.fix_at:
            path, _, number = site.rpartition(":")
            line = int(number) if number.isdigit() else None
            if not path or line is None or (ctx is not None and ctx.in_diff(path, line)):
                continue
            if any(p == path and abs(ln - line) <= SAME_PLACE for p, ln in held):
                continue
            held.append((path, line))
            where = Cite("fix", f"where the fix goes for: {issue.what[:160]}", issue.path, issue.line, issue.symbol)
            out.append(
                Issue(
                    issue.proof,
                    path,
                    line,
                    f"Fix here: {issue.what[:200]}",
                    [where],
                    issue.fix,
                    "",
                    issue.source,
                    "where the fix goes, proved by code-intel",
                    issue.confidence,
                    severity=issue.severity,
                    severity_why=issue.severity_why,
                )
            )
    return out


def _pre_gate(raw: dict[str, Any], verdict: dict[str, Any]) -> dict[str, Any]:
    """One model claim as the model gave it, before grounding, and what grounding did with it: so a run can be scored
    on what the model found as well as on what the review kept."""
    keep = ("path", "line", "what", "symbol", "fix")
    return {k: raw.get(k) for k in keep} | {"gate": "kept" if verdict["kept"] else f"not grounded: {verdict['reason']}"}


def ground(
    claims: list[dict[str, Any]], report: Report, trail: list[dict[str, Any]] | None = None
) -> tuple[list[Issue], list[str], Counter[str]]:
    """The model's claims the graph supports, each graded by its evidence; the others DEMOTED to notes with the
    graph's reason (never dropped: a reader can still see them), and counted by reason. *trail*, when given, gets
    each claim's verdict in order."""
    ctx = report.context
    verifier, facts, wrote = Verifier(ctx, report), Facts(ctx, report), _Wrote(ctx.diff if ctx is not None else None)
    kept, notes, demoted = [], [], Counter()
    for raw in claims:
        verdict = verifier(
            claim_of({"path": raw.get("path"), "line": raw.get("line"), "title": raw.get("what", ""), "symbol": raw.get("symbol", "")})
        )
        if trail is not None:
            trail.append(verdict)
        if not verdict["kept"]:
            demoted[_reason(verdict["reason"])] += 1
            notes.append(f"not grounded ({verdict['reason']}): {raw.get('what', '')}")
            continue
        issue = Issue(
            "minor",
            str(raw.get("path", "")),
            raw.get("line"),
            str(raw.get("what", "")),
            [facts.cite(e) for e in raw.get("evidence") or [] if isinstance(e, dict)],
            str(raw.get("fix", "")),
            str(raw.get("symbol") or ""),
            confidence=confidence_of(raw),
            input_claim=raw.get("input_claim"),
            side=verdict.get("side", ""),
            severity=said(raw.get("severity")),
        )
        issue = facts.grade(issue, verdict["reason"])
        issue.fix_at = facts.fix_sites(issue)
        if facts.unverified(issue):
            issue.why += "; UNVERIFIED: a claim outside the change that cites no code-intel result"
        # the reviewer says the base already had it
        if raw.get("new") is False and issue.proof != "blocker" and not wrote.the_line_of(issue):
            issue.proof, issue.why = "pre-existing", issue.why + "; the reviewer: the base already had it"
        kept.append(issue)
    return kept, notes, demoted


class Facts:
    """What code-intel knows around the change: callers and callees to ``DEPTH`` hops, and the reaching tests."""

    def __init__(self, ctx: Context, report: Report) -> None:
        changed = changed_symbols(ctx)
        self.changed_names = {_short(qual_of(i)) for i in changed | ctx.removed_ids}
        self.near = {_short(qual_of(r.sid)): r for r in walk(ctx.hix, changed, DEPTH, DEPTH)}
        self.tests = list(report.tests_to_run) + [t for c in report.changed for t in c.tests]
        self.by_id = {f.id: f for f in report.facts}
        self.by_place = {(f.path, f.line): f for f in report.facts if f.line}
        self.flags: dict[str, Any] = {f.id: f for f in report.findings}  # review_context's flags: a finding's id, and its proof sites
        self.flag_sites: dict[tuple[str, int], Any] = {(e.path, e.line): f for f in report.findings for e in f.evidence if e.line}
        self.tool_sites = tool_sites(report.stats.get("graph_tool_sites"))
        from code_intel.review.review_context import flag_spans, generator_flags

        made = generator_flags(report)  # the generators' flags count like the checks': by id, proof site, shown code
        for g in made:
            flag = self.flags.setdefault(g["id"], SimpleNamespace(id=g["id"], rule=str(g.get("rule", "")), title=str(g.get("title", ""))))
            for p in g.get("proof", []):
                if p.get("line"):
                    self.flag_sites.setdefault((p["path"], p["line"]), flag)
        self.flag_spans = flag_spans(made)
        self.made = made  # for fix_sites: the generator flags that name where a fix goes
        self.in_change = ctx.diff.changed_paths()

    def cite(self, e: dict[str, Any]) -> Cite:
        kind, symbol = str(e.get("kind", "diff")), _short(str(e.get("symbol") or ""))
        line = e.get("line") if isinstance(e.get("line"), int) else None
        c = Cite(kind, str(e.get("text", ""))[:300], str(e.get("path", "")), line, symbol)
        known = self.by_id.get(str(e.get("fact", "")).strip("[]")) or self.by_place.get((c.path, line))
        flag = (
            None if known else self.flags.get(str(e.get("fact", "")).strip("[]")) or (self.flag_sites.get((c.path, line)) if line else None)
        )
        if known is not None:  # a fact code-intel listed: its words, and its proof
            c.fact, c.proof = f"[{known.id}] {known.fact}", known.proof
        elif flag is not None:  # a flag code-intel raised (review_context): its rule and title
            c.fact = f"[{flag.id}] code-intel flag {flag.rule}: {flag.title[:160]}"
        else:
            c.fact = self._near(kind, symbol) or self._shown(c.path, line) or self._flagged(c.path, line)
        return c

    def fix_sites(self, issue: Issue) -> list[str]:
        """Where *issue*'s fix goes, as ``path:line``: for each ``fix_at`` region of a generator flag (the code a fix
        belongs in, which the flag's detector proves) that holds a line the issue's own evidence cites, those evidence
        lines strictly inside the region's body (at most 3), else the region's first line. Only regions the issue cites:
        a claim near a flag that cites none of its regions gets none (that put every pointer's def on each claim)."""
        cited = [(c.path, c.line) for c in issue.evidence if c.path and c.line]
        sites: list[str] = []
        for flag in self.made:
            for r in flag.get("fix_at", []):
                if not (r.get("path") and r.get("line")):
                    continue
                first, last = int(r["line"]), int(r.get("end_line") or r["line"])
                inside = [ln for p, ln in cited if p == r["path"] and first <= ln <= last]
                if not inside:
                    continue
                body = sorted({ln for ln in inside if ln > first})
                sites += [f"{r['path']}:{ln}" for ln in (body[:3] or [first])]
        return list(dict.fromkeys(sites))

    def _flagged(self, path: str, line: int | None) -> str:
        """A line inside code a review_context generator's flag showed ("" when none did)."""
        if line is None:
            return ""
        rule = next((r for a, b, r in self.flag_spans.get(path, ()) if a <= line <= b), None)
        return f"code-intel flag {rule}: shown code {path}:{line}" if rule is not None else ""

    def _shown(self, path: str, line: int | None) -> str:
        """A site one of the model's code-intel tool calls returned (``--graph-tools``): its line, or a block of code
        that holds it ("" when none did)."""
        if line is None:
            return ""
        for a, b in self.tool_sites.get(path, ()):
            if a <= line <= b:
                return f"code-intel tool result {path}:{a}" + (f"-{b}" if b != a else "")
        return ""

    def unverified(self, issue: Issue) -> bool:
        """A claim about code outside the change that cites no code-intel result."""
        return bool(issue.path) and issue.path not in self.in_change and not any(c.fact for c in issue.evidence)

    def _near(self, kind: str, symbol: str) -> str:
        """What the graph knows of *symbol* as a *kind* near the change ("" when nothing)."""
        reached = self.near.get(symbol)
        if kind in ("caller", "callee") and reached is not None and reached.direction == kind:
            return f"{kind} of `{_short(qual_of(reached.via))}`, {reached.hop} hop{'s' * (reached.hop > 1)}"
        if kind == "test" and symbol and any(symbol in t for t in self.tests):
            return "a test that reaches the change"
        return ""

    def grade(self, issue: Issue, place: str) -> Issue:
        """The proof the evidence gives (a model claim is never a blocker on its own word)."""
        if not self._about_change(issue, place):
            issue.proof, issue.why = "pre-existing", "away from the change, and names no changed symbol"
        elif proved := list(dict.fromkeys(c.fact for c in issue.evidence if c.proof)):
            issue.proof, issue.why = "blocker", "proved by code-intel: " + "; ".join(proved[:2])
        elif cited := list(dict.fromkeys(c.fact for c in issue.evidence if c.fact and not c.fact.startswith("[doc:"))):
            # each fact once; a passage of the project's docs shows intent, not a defect, so it is no proof
            issue.proof, issue.why = "major", "cites code-intel: " + "; ".join(cited[:3])
        elif docs := list(dict.fromkeys(c.fact for c in issue.evidence if c.fact.startswith("[doc:"))):
            issue.why = "cites the project's docs only (intent, not a defect): " + "; ".join(docs[:2])
        else:
            issue.why = "no code-intel fact cited"
        return issue

    def _about_change(self, issue: Issue, place: str) -> bool:
        """On the change, in code that calls it or that it calls, in a test of it, or naming a changed symbol."""
        named = {_short(issue.symbol)} | {c.symbol for c in issue.evidence}
        return any(p in place for p in _ABOUT_CHANGE) or bool(named & self.changed_names)


def tool_sites(draws: Any) -> dict[str, list[tuple[int, int]]]:
    """The sites the model's code-intel tool calls returned (the report's ``graph_tool_sites``: per draw, ``path:line``
    or ``path:first-last`` strings), by path, every draw's together."""
    sites: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for site in (s for draw in draws or [] if isinstance(draw, list) for s in draw if isinstance(s, str)):
        path, _, where = site.rpartition(":")
        a, _, b = where.partition("-")
        if path and a.isdigit() and (not b or b.isdigit()):
            sites[path].append((int(a), int(b or a)))
    return dict(sites)


def _plain(raw: dict[str, Any]) -> Issue:
    cites = [
        Cite(
            str(e.get("kind", "diff")),
            str(e.get("text", ""))[:300],
            str(e.get("path", "")),
            e.get("line") if isinstance(e.get("line"), int) else None,
            str(e.get("symbol") or ""),
            side="LEFT" if e.get("side") == "LEFT" else "",
        )
        for e in raw.get("evidence") or []
        if isinstance(e, dict)
    ]
    return Issue(
        "minor",
        str(raw.get("path", "")),
        raw.get("line"),
        str(raw.get("what", "")),
        cites,
        str(raw.get("fix", "")),
        str(raw.get("symbol") or ""),
        why="plain-model control: no code-intel",
        side="LEFT" if raw.get("side") == "LEFT" else "",
        severity=said(raw.get("severity")),
        confidence=confidence_of(raw),
    )


def confidence_of(raw: dict[str, Any]) -> int | None:
    """The model's 0-10 confidence in a claim, or None when it gave none."""
    v = raw.get("confidence")
    try:
        return max(0, min(10, round(float(v)))) if v is not None and not isinstance(v, bool) else None
    except (TypeError, ValueError, OverflowError):  # JSON has numbers without an end, 1e999
        return None


def _reason(reason: str) -> str:
    """A drop reason without its specifics (the names and lines), for the summary's counts."""
    return re.sub(r"`[^`]*`|\b\d+\b|\S+/\S+", "_", reason).split(":")[0].strip()


def _short(name: str) -> str:
    return PurePosixPath(name.replace(".", "/")).name if name else ""
