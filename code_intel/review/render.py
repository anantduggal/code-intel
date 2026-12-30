"""Render a review report: terminal text, or markdown for a PR comment."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from typing import TYPE_CHECKING

from code_intel.review.issues import UNRANKED
from code_intel.review.model import Finding, Report
from code_intel.review.price import price_line

if TYPE_CHECKING:
    from code_intel.review.accepted import Accepted
    from code_intel.review.after import After
    from code_intel.review.design import DesignNote
    from code_intel.review.issues import Answer, Cite, Issue


def _loc(path: str, line: int | None) -> str:
    return f"{path}:{line}" if line else path


def _at(i: Issue) -> str:
    """Where an issue stands; a line that the change removed says so, since the file has another line of that number now."""
    return _loc(i.path, i.line) + (" (before)" if i.side == "LEFT" else "")


def _in(i: Issue) -> str:
    """The function that it stands in."""
    return f" in `{_flat(i.symbol).replace('`', '')}`" if i.symbol else ""


def _short(sha: str) -> str:
    return sha if sha == "WORKTREE" else sha[:10]


def _compared(report: Report) -> str:
    if report.compared:
        return f"code-intel review: {report.compared}"
    return f"code-intel review {report.base} ({_short(report.base_sha)}) → {report.head} ({_short(report.head_sha)})"


def _prefixed(prefix: str, lines: list[str], end: str = "") -> list[str]:
    return [f"{prefix}{line}{end}" for line in lines]


# -- the review's answer: ISSUES first (code_intel.review.issues) -------------------------------------------------------


def render_answer(report: Report, answer: Answer) -> str:
    """Terminal text: the header, the count line, each issue (severity, place, one sentence, code-intel's evidence,
    the fix), then the BUGS ALREADY THERE, the DESIGN NOTES, NOTES and SUMMARY. The count line is first, whatever the
    review found. The worst issues stand first and each is shown whole, a low one too: the grade can be wrong."""
    out = [_header(report, answer), "", answer.headline(), *_prefixed("INCOMPLETE REVIEW: ", report.problems),
           *_prefixed("NOT IN THE GRAPH: ", report.not_in_graph)]
    out += [line for n, issue in enumerate(answer.issues, 1) for line in _issue_text(n, issue)]
    if answer.pre_existing:
        out += ["", "BUGS ALREADY THERE (not from this change; real, and worth fixing)"]
        out += [line for n, issue in enumerate(answer.pre_existing, 1) for line in _issue_text(n, issue)]
    out += _repeated_code(answer)
    out += _design_text(answer)
    if answer.graph_flags:
        out += ["", "CODE-INTEL FLAGS (its checks' findings, not ranked with the issues)"]
        out += [line for i in answer.graph_flags for line in (f"  - {_loc(i.path, i.line)}  {_flat(i.what)}", *_also(i, "    also  "))]
    if untrue := _not_as_described(report):
        out += ["", "THE DESCRIPTION AND THE CHANGE DO NOT AGREE", *(f"  - {_loc(f.path, f.line)}  {_with_the_quote(f)}" for f in untrue)]
    if answer.left_out:
        out += ["", "LEFT OUT (the author names and accepts it)"]
        out += [line for a in answer.left_out for line in _left_out(a)]
    out += ["", "NOTES", *(f"  - {n}" for n in answer.notes)] if answer.notes else []
    return "\n".join([*out, "", "SUMMARY", f"  {_summary(report, answer)}", *_prefixed("  ", _price(report))]) + "\n"


def _left_out(a: Accepted, md: bool = False) -> list[str]:
    """Its grade, its place, the remark and the author's words, with their place in the change; and what it rests on, where our own checks found it, too."""
    i, where = a.issue, "" if a.at in ("", "description") else f" ({f'`{a.at}`' if md else a.at})"
    place, gap = (f"`{_at(i)}`", " ") if md else (_at(i), "  ")
    said, words = (_shown(_first_line(i.what)), _shown(_flat(a.words))) if md else (_first_line(i.what), _flat(a.words))
    proof = [] if i.source == "model" else [_cite(c, md=md) for c in i.evidence[:4]]
    line = f"{'- ' if md else '  - '}{i.severity.upper()} {place}{gap}{said}{gap}The author{where}: \u201c{words}\u201d"
    return [line, *_also(i, "    - also: ", md), *(f"    - {cite}" for cite in proof)]


def _shown(text: str) -> str:
    """*text* in Markdown, where an open ``<!--`` hides all that comes after it, but in code."""
    return re.sub(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)|<!--", lambda m: "&lt;!--" if m[0] == "<!--" else m[0], text, flags=re.DOTALL)


def _not_as_described(report: Report) -> list[Finding]:
    """What the check of the author's words against the change found, but for the notes. The model is not shown it."""
    return [f for f in report.findings if f.source == "description" and f.severity != "info"]


def _with_the_quote(f: Finding) -> str:
    return " ".join([_flat(f.title), *(f"({_flat(e.note)})" for e in f.evidence if e.path == "(description)")])


def render_fixes(issues: list[Issue], after: After) -> str:
    """What is printed below a review in a terminal when it comes: how each problem comes about, and its fix."""
    if after.missing:
        return f"\nNo fixes are suggested: {after.missing}\n"
    out = ["", "HOW EACH COMES ABOUT, AND ITS FIX"]
    for n, i in enumerate(issues, 1):
        same = f"the same as {after.same[n]}" if n in after.same else ""
        said = [f"   {name:10} {_flat(text)}" for name, text in (("how", i.how), ("fix", i.fix), ("is", same)) if text]
        out += ["", f"{n}  {_at(i)}", *(said or ["   (nothing was said of this one)"])]
    return "\n".join(out) + "\n"


def _proof(issue: Issue) -> str:
    """How well the issue is shown, and by what; for one that nobody looked at, only what is known of it."""
    why = _flat(issue.why)
    return why if issue.proof == UNRANKED else f"{issue.proof}: {why}" if why else issue.proof


def _also(issue: Issue, before: str, md: bool = False) -> list[str]:
    """What another answer says of the same failure, and what the author says of it, a line each: wherever an issue is shown, all that was said of it is."""
    more = [*issue.also, *([f"the author says: {issue.author_says}"] if issue.author_says else [])]
    return [before + (_shown(_flat(said)) if md else _flat(said)) for said in more]


def _issue_text(n: int, issue: Issue) -> list[str]:
    grade = f"{issue.severity.upper():10} "
    out = ["", f"{n}  {grade}{_at(issue)}" + _sym(issue.symbol), f"   {_flat(issue.what)}"]
    out += _also(issue, f"   {'also':10} ")
    out += [f"   {'evidence' if k == 0 else '':9} {c.kind:6}  {_cite(c)}" for k, c in enumerate(issue.evidence[:4])]
    out += [f"   {'how':10} {_flat(issue.how)}"] if issue.how else []
    out += [f"   fix        {_inert(issue.fix)}"] if issue.fix else []
    out += [f"   {'severity':10} {_flat(issue.severity_why)}"] if issue.severity_why else []
    return out + ([f"   {'note' if issue.proof == UNRANKED else 'proof':10} {proof}"] if (proof := _proof(issue)) else [])


def render_answer_markdown(report: Report, answer: Answer) -> str:
    """The PR body: the count line, a table of the issues, each issue with its evidence folded, then NOTES, SUMMARY
    and a machine line for CI (``<!-- code-intel-review: {...} -->``)."""
    lines = ["### code-intel review", "", f"**{answer.headline()}**", "", *([f"Reviewed: {report.compared}.", ""] if report.compared else []),
             *_prefixed("> **Incomplete review:** ", report.problems, end="\n"),
             *_prefixed("> **Not in the graph:** ", report.not_in_graph, end="\n")]
    if answer.issues:
        lines += ["| # | severity | where | what |", "|---|---|---|---|"]
        lines += [f"| {n} | {i.severity}{', there before' if i.older else ''} | `{_at(i)}`{_in(i)} | {_cell(i.what)} |" for n, i in enumerate(answer.issues, 1)]
    for n, issue in enumerate(answer.issues, 1):
        lines += ["", f"#### {n}. {issue.severity.upper()} · `{_at(issue)}`", "", issue_comment(issue)]
    if answer.pre_existing:
        lines += ["", "**Bugs already there** (not from this change; real, and worth fixing)"]
        lines += [part for i in answer.pre_existing for part in ("", f"- `{_loc(i.path, i.line)}` {issue_comment(i)}")]
    reuse_at = len(lines)
    lines += _design_markdown(answer)
    if answer.graph_flags:
        lines += ["", "**Code-intel flags** (its checks' findings, not ranked with the issues)", ""]
        lines += [line for i in answer.graph_flags for line in (f"- `{_loc(i.path, i.line)}` {_cell(i.what)}", *_also(i, "  - also: ", md=True))]
    if untrue := _not_as_described(report):
        lines += ["", "**The description and the change do not agree**", ""]
        lines += [f"- `{_loc(f.path, f.line)}` {_shown(_with_the_quote(f))}" for f in untrue]
    if answer.left_out:
        lines += ["", "**Left out** (the author names and accepts it)", ""]
        lines += [line for a in answer.left_out for line in _left_out(a, md=True)]
    lines += ["", "**Notes**", "", *(f"- {_shown(_flat(n))}" for n in answer.notes)] if answer.notes else []
    counts = replace(answer, issues=[issue for issue in answer.issues if not issue.older]).counts()  # a gate counts what is new, as --fail-on does
    lines += ["", f"_{_summary(report, answer)}_", "", *_prefixed("", _price(report), end="\n"),
              f"<!-- code-intel-review: {json.dumps(counts, separators=(',', ':'))} -->"]
    if answer.repeated_code:
        from code_intel.pr.markdown import GITHUB_LIMIT  # Match the limit of the PR comment sink.

        room = GITHUB_LIMIT - sum(len(line) + 1 for line in lines)
        lines[reuse_at:reuse_at] = _repeated_code(answer, md=True, room=room)
    return "\n".join(lines) + "\n"


def _repeated_code(answer: Answer, md: bool = False, room: int | None = None) -> list[str]:
    if not answer.repeated_code:
        return []
    out = ["", "**Suggested code reuse**" if md else "SUGGESTED CODE REUSE", ""]
    budget = room - sum(len(line) + 1 for line in out) if room is not None else None
    entries = []
    for pair in answer.repeated_code:
        title = f"{_flat(pair.changed.title())} and {_flat(pair.existing.title())}"
        body = f"{pair.summary} {pair.suggestion}"
        entry = [f"- {_inert(title)}", f"  {_inert(body)}"] if md else [f"  {title}", f"    {_flat(body)}"]
        if budget is not None:
            budget -= sum(len(line) + 1 for line in entry)
            if budget < 0:
                break
        entries.append((pair, entry))
    for pair, entry in entries:
        out.extend(entry)
        if not md:
            continue
        details = ["", "<details><summary>Both implementations</summary>", ""]
        for place in (pair.changed, pair.existing):
            details.extend((_inert(place.title()), "", place.text(), ""))
        details.extend(("</details>", ""))
        size = sum(len(line) + 1 for line in details)
        if budget is None or size <= budget:
            out.extend(details)
            if budget is not None:
                budget -= size
    return out if entries else []


def _backing(note: DesignNote, md: bool = False) -> str:
    """What backs a design note: the project's docs it cites, and the quoted line that makes the choice."""
    tick = "`" if md else ""
    docs = f"the docs {', '.join(f'{tick}[{d}]{tick}' for d in note.docs)}; " if note.docs else "the code only; "
    return docs + f"the change {tick}{_first_line(note.text)}{tick}"


def _design_text(answer: Answer) -> list[str]:
    """DESIGN NOTES: each decision the change makes, with the alternative, why, and what backs it."""
    out = ["", "DESIGN NOTES"] if answer.design else []
    for n, d in enumerate(answer.design, 1):
        out += [f"{n}  {_loc(d.path, d.line)}", f"   choice       {_flat(d.choice)}", f"   alternative  {_flat(d.alternative)}",
                f"   why          {_flat(d.why)}", f"   backed by    {_backing(d)}"]
    return out


def _design_markdown(answer: Answer) -> list[str]:
    out = ["", "**Design notes**", ""] if answer.design else []
    for d in answer.design:
        out += [f"- `{_loc(d.path, d.line)}`: {_cell(d.choice)}", f"  - instead of: {_cell(d.alternative)}",
                f"  - why: {_cell(d.why)}", f"  - backed by: {_backing(d, md=True)}"]
    return out


def issue_comment(issue: Issue) -> str:
    """One issue as a PR comment, inline at its line: severity, place and sentence, the evidence, the fix."""
    what, fix, bad = _shown(_inert(issue.what)), _shown(_inert(issue.fix)), _shown(_flat(issue.severity_why))
    how = _shown(_flat(issue.how))
    where = f"`{_at(issue)}`{_in(issue)}: " if issue.symbol else ""  # a comment on a line can stand beside the one that it is about
    lines = [f"**{issue.severity.upper()}** · {where}{what}", *_also(issue, "\nAlso: ", md=True)]
    if issue.evidence:
        lines += ["", "Evidence" if issue.proof == UNRANKED else "Evidence (code-intel)", *(f"- {c.kind} {_cite(c, md=True)}" for c in issue.evidence)]
    lines += [f"\n**How it comes about:** {how}"] if how else []
    lines += [f"\n**Fix:** {fix}"] if fix else []
    said = [f"Severity: {bad}." if bad else "", "" if not (proof := _shown(_proof(issue))) else f"Proof: {proof}."]
    why = " ".join(filter(None, said)) if issue.proof != UNRANKED else " ".join(filter(None, [said[0], _shown(_flat(issue.why))]))
    return "\n".join(lines + ([f"\n_{why}_"] if why else []))


def _header(report: Report, answer: Answer) -> str:
    with_graph = " + code-intel" if answer.by_facts and report.context is not None else ""  # the agent that searches the graph has it in its own name
    who = answer.model + with_graph if answer.model else "no answer from the model" if answer.read == "nobody" else "code-intel checks only (no model)"
    return (f"{_compared(report)}    {len(report.files)} file(s) · " + (f"{len(report.changed)} changed symbol(s) · " if report.context is not None else "") + who)


def _cite(c: Cite, md: bool = False) -> str:
    """One evidence line. The cited code is its first non-blank line (… when more was cut), so a snippet of several
    lines, a diff hunk say, never breaks the layout or a Markdown code span."""
    where, sym = (f"`{_loc(c.path, c.line)}`" if md else _loc(c.path, c.line)), (f" `{c.symbol}`" if c.symbol else "")
    where += " (before)" if c.side == "LEFT" else ""  # the head has another line of that number
    code = _first_line(c.text)
    text = f": {_code(code)}" if md and code else f": {code}" if code else ""
    return f"{where}{sym}{text}" + (f"  (code-intel: {c.fact})" if c.fact else "")


def _first_line(text: str, cap: int = 160) -> str:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    first = _inert(lines[0]) if lines else ""
    return first[:cap] + (" …" if len(lines) > 1 or len(first) > cap else "")


#: Signs that are not shown but obeyed: a terminal's, but for the end of a line and the tab, and those that turn the direction of a text.
_OBEYED = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def _inert(text: str) -> str:
    """*text* as it is, without the signs by which whoever wrote it could wipe or change what stands beside it."""
    return _OBEYED.sub("", text.replace("\r\n", "\n"))


def _flat(text: str) -> str:
    """A sentence on one line: newlines and runs of spaces become one space."""
    return " ".join(_inert(text).split())


def _cell(text: str) -> str:
    """*text* as one Markdown table cell: on one line, its pipes escaped."""
    return _shown(_flat(text)).replace("|", "\\|")


def _code(text: str) -> str:
    """*text* as a Markdown code span, fenced with two backticks when it holds one."""
    return f"`` {text} ``" if "`" in text else f"`{text}`"


def _sym(symbol: str) -> str:
    return f"  `{symbol}`" if symbol else ""


def _price(report: Report) -> list[str]:
    return [price_line(cost)] if (cost := report.stats.get("api_price")) else []


def _summary(report: Report, answer: Answer) -> str:
    parts = [answer.headline()]
    if UNRANKED in answer.proof_counts():
        twice = report.stats.get("model_prompt", {}).get("draws") == 2
        many = max(1 + twice, report.stats.get("with_graph", {}).get("steps") or 1)  # a long change is read in parts
        parts.append(f"one model, asked {('once', 'twice')[many - 1] if many < 3 else f'{many} times'}: another run can say other things; {'without --quick, ' if twice else ''}"
                     "--checker claude has Claude check it")
    elif answer.model:
        drops = ", ".join(f"{why}: {n}" for why, n in answer.dropped.most_common())
        parts.append(f"the model made {answer.claims} claim(s); {sum(answer.dropped.values())} moved to NOTES as not grounded"
                     + (f" ({drops})" if drops else "")
                     + (f", {answer.repeats} shown with another one that reports the same failure" if answer.repeats else ""))
        parts.append(f"{answer.checked_by} disputed {answer.rejected} (kept, last), left {answer.unverified} unverified"
                     if answer.checked_by else "UNVERIFIED by a second model family")
    if answer.pre_existing:
        parts.append(f"{len(answer.pre_existing)} bug(s) already there")
    el = report.stats.get("total_s", report.stats.get("elapsed_s"))  # the whole review, model and checker included
    return " · ".join(parts + ([f"{el:.0f} s"] if el is not None else []))
