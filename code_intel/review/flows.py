"""What stands around the run of the agent (:mod:`code_intel.review.one_reader`): both graphs of the change, what a review may cost, how the answer is read and
joined with what the program noticed by itself (:mod:`code_intel.review.certain`), and the arguments of the command."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import posixpath
import re
import signal
import subprocess
import sys
import threading
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field, replace
from functools import partial, reduce
from pathlib import Path
from typing import Any, NamedTuple

from code_intel.constants import ASIDE_KINDS, DEFINITION_KINDS
from code_intel.models import Node
from code_intel.repo_top import top_of
from code_intel.review import alone, cited, graph_tools, on_purpose, severity
from code_intel.review.already_there import Candidate
from code_intel.review.around import BY_THE_AUTHOR
from code_intel.review.backend import (
    CODEX_MODEL,
    UnreadAnswer,
    WasEnded,
    apart,
    is_a_stop,
    why_it_ended,
)
from code_intel.review.checks import Context, Index, build_context, is_test_path, span
from code_intel.review.code_of import lines_given, named_place
from code_intel.review.coverage import coverage
from code_intel.review.describe import parse
from code_intel.review.engine import examined
from code_intel.review.graph_tools import COST, ROOM, asked_as, shortly, unheard
from code_intel.review.issues import SAME_PLACE, Issue, as_one, as_said
from code_intel.review.linemap import git_diff
from code_intel.review.llm import _answer_object, _exact_answer_object, as_json, diff_text
from code_intel.review.model import IN_A_REPORT, Report
from code_intel.review.price import Reply, Use
from code_intel.review.replies import closes_a_row, object_of, repaired
from code_intel.review.scratch import scratch_folder
from code_intel.review.snapshot import WORKTREE, SnapshotBuilder, resolve_ref
from code_intel.review.start import PLACES, Lead
from code_intel.review.too_large import Read
from code_intel.review.ways.links import one_line
from code_intel.review.whole import Whole, unread_notices
from pipeline.build_memory import Loading, build_collection_interval

#: The net under a run that hangs, a quarter of an hour: so long the questions to the graph are answered, and so much more the answer may take. One end for
#: both, for nothing shows from outside when the writing begins. What bounds a review are its tokens, and the model hears of those alone.
SECONDS, WRITING = 720, 180
EFFORT = "medium"  # of the model, whatever the user's codex has for it: how it was measured
_NOTED = 10  # leads that nobody checked, each in a note
_STANDS_IN = DEFINITION_KINDS | ASIDE_KINDS
#: What a review may cost, counted in new tokens: 0.40 dollars at the standard speed. A million of them cost 2 dollars, or 2.50 where they go into the cache,
#: and codex does not say how many do; so all count as the dearer ones. One that is sent again in a later round costs a 25th of that, one of the answer four
#: times as much. Where that is more, it may cost two thirds of what a model of the next class takes to read the same text alone, and that is 3.5 times what
#: the question took; but never more than a dollar. At a quicker speed (backend.SPEEDS) all this is as many times dearer as the speed is, and nothing here
#: changes: a review reads as much at each.
REVIEW, TIMES, NEVER_OVER = 160_000, 2 / 3 * 3.5, 400_000
AGAIN, OF_THE_ANSWER = 1 / 25, 4
ANSWER = 10_000  # tokens to think and to answer; a longer answer costs more, and nothing here can end it
FOR_WRITING = 1 / 10  # of what may be read is kept back, so that an answer is written before all is used up
#: Of a token of code, what estimate_tokens says: it reckons with 4 characters, and code has 2.9 to 3.6 (fourteen reviews, as the service counted them).
CODE = 2.9 / 4


def left_after(question: int) -> int:
    """How many tokens may still be read after a *question* of so many, by what a review may cost."""
    asked = int(question / CODE)
    return int(max(max(REVIEW, min(TIMES * asked, NEVER_OVER)) - asked - OF_THE_ANSWER * ANSWER, 0) * CODE)


# -- the question and its answer ------------------------------------------------------------------------------------------


def _release_pages() -> None:
    """Return free pages once between the last refresh and indexing, where the allocator supports it."""
    if sys.platform not in ("linux", "darwin"):
        return
    try:
        libc = ctypes.CDLL(None)
        if sys.platform == "linux":
            trim = libc.malloc_trim
            trim.argtypes = [ctypes.c_size_t]
            trim(0)
        else:
            relieve = libc.malloc_zone_pressure_relief
            relieve.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
            relieve.restype = ctypes.c_size_t
            relieve(None, 0)
    except (AttributeError, OSError):
        # Some allocators, including musl, do not expose a release operation.
        return


@contextmanager
def graphs(
    repo: Path,
    base: str,
    head: str,
    cache: Path | None = None,
    at_once: Callable[[Report, str], None] = lambda _report, _change: None,
    judged: bool = True,
    loading: Loading = nullcontext,
) -> Iterator[tuple[Report, str]]:
    """Both sides of the change, and its text. They stay as they are now while they are asked, also where somebody goes on writing in the open
    files. No check of the review is run: the agent looks for itself. Both graphs live until it ends, so Python's collector does not walk
    them again and again, in the middle of an answer. *at_once* hears of the change before they are built. *judged*: see
    :meth:`code_intel.review.snapshot.SnapshotBuilder.at`; the checks need it (:func:`code_intel.review.engine.examined`). *loading*: entered while a
    kept graph is read, and while the indexes are laid."""
    repo = repo.resolve()
    with build_collection_interval(), SnapshotBuilder(repo, cache_dir=cache, log=say, loading=loading) as builder:
        if head == WORKTREE:
            builder.keep_open_files()
        shas = [ref if ref == WORKTREE else resolve_ref(repo, ref) for ref in (base, head)]
        diff, text = git_diff(repo, *shas), diff_text(repo, *shas)
        report = Report(base, head, shas[0], shas[1], change=text)
        at_once(report, text)
        if diff.files:
            say("the graphs of both sides")
            before = builder.at(shas[0], judged=judged)
            say("the graph of the base is there")
            after = builder.at(shas[1], seed=before, judged=judged)
            say("the graph of the head is there")
            # The last refresh and any cache writes have finished. Only refresh needs these records.
            before.graph.kept = {}
            after.graph.kept = {}
            _release_pages()
            with loading():
                was, now = Index.of(before, defer=True), Index.of(after, defer=True)
            parsed = coverage(diff, was, now)
            report.context, report.not_in_graph = build_context(was, now, diff, parsed), parsed.not_in_graph
        yield report, text


def _lead(issue: Issue) -> Lead:
    """What a check of the graph found, as the reader gets it: with the places that it rests on."""
    at = [(cite.path, cite.line) for cite in issue.evidence if cite.path and cite.line and cite.side != "LEFT"]
    at.sort(key=lambda one: is_test_path(one[0]))
    return Lead(one_line(issue.what, 300), list(dict.fromkeys(at)) or [(issue.path, issue.line or 1)], at=_place(issue))


def _listed(ctx: Context, leads: Sequence[Lead]) -> str:
    """All that the program noticed, in one list: "(none)" only where that is nothing at all."""

    def place(path: str, line: int) -> str:
        around = cited.innermost([n for n in ctx.hix.by_file.get(path, []) if n.kind in _STANDS_IN], line)
        return f"{path}:{line}{f' in {around}' if around else ''}"

    rows = []
    for n, lead in enumerate(leads, 1):
        by_file: dict[str, list[int]] = {}
        for path, line in lead.places[:PLACES]:
            by_file.setdefault(path, []).append(line)
        at = [place(path, *lines) if len(lines) == 1 else f"{path}:{', '.join(map(str, lines))}" for path, lines in by_file.items()]
        places = "" if [f"{path}:{line}" for path, line in lead.places] == [lead.at] else f" At {', '.join(at)}"
        if more := lead.places[PLACES:]:
            places += f" and {len(more)} more in {len({path for path, _ in more})} files: callers(name) has them"
        rows.append(f"{n}. {lead.at}{' ' if lead.at else ''}{lead.what}{places}")
    return "## LEADS\n" + ("\n".join(rows) or "(none)")


def _place(issue: Issue) -> str:
    return f"{issue.path}:{'b' if issue.side else ''}{issue.line}"


def on_one_line(ctx: Context, text: str) -> str:
    """The *text* of a question; git allows a line break in the name of a file, and no name begins a line of its own there."""
    return alone.on_one_line(text, {*ctx.head.files, *ctx.base.files})


@dataclass
class Flows:
    issues: list[Issue]
    certain: list[Issue]  # what the program noticed and the agent confirmed
    seconds: float
    calls: int
    uses: list[Use]  # what each call of the model took
    left: str = ""  # why it had to end before it was through
    looked: int = 0  # how many places around the change the agent opened
    open: list[str] = field(default_factory=list)  # why not every place was looked at; only without one "nothing breaks" can be said
    graph_seconds: float = 0.0  # for both graphs
    first: list[str] = field(default_factory=list)  # what stands at the top: that the change is too large, and what was not read
    leads: list[dict[str, Any]] = field(default_factory=list)  # what the program noticed, each with what the agent says of it
    dropped: list[dict[str, Any]] = field(
        default_factory=list
    )  # leads that a line of the project disproves, each with that line; and what the author wants, with the words that say so
    unread: dict[str, str] = field(default_factory=dict)  # every file of the change that was not read, or not whole, and why
    problems: list[str] = field(default_factory=list)  # a part of the change that nobody answered for: the review is incomplete
    notes: list[str] = field(default_factory=list)  # which files no question held
    steps: int = 1  # how often the model was asked; 0 where it was not, for no file of the change can be read
    cacheable: str = ""  # snapshot identity, only for complete graph reviews
    cache_inputs: list[dict[str, dict[str, list[str]]]] = field(default_factory=list)
    answer: str = ""  # as it came
    repeated_code: list[Candidate] = field(default_factory=list)
    ruled_out: list[dict[str, str]] = field(default_factory=list)  # what the agent took for a bug and dropped
    examined: dict[str, Any] | None = (
        None  # what the checks and the graph say of the change (Report.examined); None: there was no graph, a check broke, or nobody reads it
    )
    unanswered: list[Issue] = field(default_factory=list)  # what the program is certain of and the agent said nothing of

    def to_dict(self) -> dict[str, Any]:
        rows: dict[str, Any] = {
            "certain": [issue.to_dict() for issue in self.certain],
            "unanswered": [issue.to_dict() for issue in self.unanswered],
            "seconds": round(self.seconds, 1),
            "calls": self.calls,
        }
        rows |= {"graph_seconds": round(self.graph_seconds, 1), "left": self.left, "looked": self.looked, "open": self.open}
        rows |= {"steps": self.steps}
        rows |= {"first": self.first, "problems": self.problems, "notes": self.notes, "unread": self.unread}
        rows |= {"leads": self.leads, "dropped": self.dropped}
        rows |= {"uses": [asdict(use) for use in self.uses]}
        if self.cacheable:
            rows.update(cacheable=self.cacheable, cache_inputs=self.cache_inputs)
        if self.repeated_code:
            rows["repeated_code"] = [pair.to_dict() for pair in self.repeated_code]
        if self.ruled_out:
            rows["ruled_out"] = self.ruled_out
        if self.examined is not None:
            rows["examined"] = self.examined
        return {"issues": [issue.to_dict() for issue in self.issues], **rows}


_NOTHING = re.compile(r"\W*(?:none|no|n/?a|empty)?\W*", re.I)


def read_answer(
    text: str, report: Report, repo: Path, model: str, handed_in: Sequence[dict[str, Any]] = (), *, parsed: dict[str, object] | None = None
) -> list[Issue]:
    """The issues of an answer, in the form of the review's own: the place that breaks, the chain as how it comes about, and as evidence first
    the changed line that it comes from. An answer that is none is an error, not "no issues". *handed_in*: what came before it; the answer adds to that,
    or takes it back. Another one at the same line is another one. *parsed* is the object already read by :func:`_finished`, when available."""
    said = _answer_object(text) if parsed is None else parsed
    if "issues" not in said and said.keys() & {"withdrawn", "ruled_out"}:  # of a reader who hands in each by itself
        said["issues"] = []
    issue_rows = said.get("issues")
    if not isinstance(issue_rows, list):
        raise UnreadAnswer(f"the answer has no list of issues: {text[:200]!r}")
    rows = [row if isinstance(row, dict) else {"what": row} for row in issue_rows if not (isinstance(row, str) and _NOTHING.fullmatch(row))]
    back = said.get("withdrawn")
    again = {_same(row) for row in rows}
    kept = {same: row for row in handed_in if (same := _same(row)) not in again}  # the same one twice is one
    rows = [*_not_taken_back(kept, back if isinstance(back, list) else ()), *rows]
    lines_of, claims = cited.sides(report, repo), list[dict[str, Any]]()
    for row in rows:
        cites = row.get("evidence")
        proof = [*([f"diff {row['from']}"] if row.get("from") else []), *(cites if isinstance(cites, list) else [])]
        worst = "" if _NOTHING.fullmatch(said_so := str(row.get("worst") or "").strip()) else said_so
        alike = {} if any(row.get(key) for key in alone.SENTENCE) else {"what": worst}
        if (claim := alone.claim_of(row | alike | {"evidence": proof}, lines_of)) is not None:
            if worst and worst.rstrip(".") not in claim["what"]:  # one text for whoever reads it
                claim["what"] = f"{claim['what'].rstrip('. ')}. {worst}"
            claims.append(claim | {"meant": row["meant"]} if isinstance(row.get("meant"), str) else claim)
    issues = as_said(report, claims, model).issues
    for issue, claim in zip(issues, claims, strict=True):
        issue.how, issue.source, issue.meant = str(claim.get("chain") or ""), "model+graph", str(claim.get("meant") or "")
    return severity.worst_first(issues)


def _not_taken_back(kept: Mapping[tuple[str, str], dict[str, Any]], back: Iterable[object]) -> list[dict[str, Any]]:
    """What stands of the issues that were handed in. One is taken back by its place and its first words. Of several at one line a place alone does not say which, nor do words
    with which two begin or none: then they stand, but where as many are taken back as there are."""
    gone, by_place = set[tuple[str, str]](), Counter[str]()
    for one in map(str, back):
        at = _as_place(one)
        place = _PLACE.match(one := one.strip("` "))
        said = re.findall(r"\w+", one[place.end() :].casefold()) if place else []
        begins = [same for same in kept if same[0] == at and said and _begins(re.findall(r"\w+", same[1].casefold()), said)]
        if len(begins) == 1:
            gone.add(begins[0])
        else:
            by_place[at] += 1
    there = Counter(at for at, what in kept if (at, what) not in gone)
    return [row for same, row in kept.items() if same not in gone and by_place[same[0]] < there[same[0]]]


def _begins(what: Sequence[str], said: Sequence[str]) -> bool:
    many = min(len(what), len(said))
    return many > 0 and what[:many] == said[:many]


def _same(row: dict[str, Any]) -> tuple[str, str]:
    """The place of an issue, as it is taken back by, and its words."""
    return _as_place(f"{row.get('path')}:{row.get('line')}"), str(row.get("what"))


_PLACE = re.compile(r"(.+?):(b?\d+)(?!\w)(?:-b?\d+)?")


def _as_place(said: str) -> str:
    """A place in one form, whether it is written with ./ before it, in backquotes, or with more behind its line."""
    place = _PLACE.match(said.strip("` "))
    return f"{posixpath.normpath(place[1])}:{place[2]}" if place else said


def _rows_of(said: object, most: int, ctx: Context) -> Iterator[tuple[int, dict[str, Any], str, tuple[str, int, str]]]:
    """The rows of one list of an answer that name a number up to *most*: that number, the row, the reason that it gives, and the line that it rests on
    (:func:`_that_line`)."""
    for row in said if isinstance(said, list) else ():
        n, why = (row.get("n"), one_line(str(row.get("why") or ""), 400)) if isinstance(row, dict) else (None, "")
        if type(n) is int and 1 <= n <= most and isinstance(row, dict):
            yield n, row, why, _that_line(str(row.get("at") or ""), str(row.get("code") or ""), ctx)


class _Around:
    """What a line stands in, by the graph: the innermost function, class, field or constant, so that whoever reads of a place finds it."""

    #: What stands behind the path in ``shop/pay.py:6``, ``shop/pay.py:6-9`` and ``shop/pay.py:b6``, a line of the old file.
    _LINE = re.compile(r":(?P<old>b?)(?P<line>\d{1,9})(?:[-–,/]\d{1,9})*(?![\w:])")
    _STARTS = re.compile(
        r"^|(?<=[\s`'\"()\[\]{}<>,;:=|*])"
    )  # where a path can begin in a sentence; one can have such a character inside, too
    _LONGEST = 400  # characters of a path

    def __init__(self, ctx: Context, change: str) -> None:
        self._sides, self._snaps = {"": ctx.hix, "LEFT": ctx.bix}, (ctx.head, ctx.base)
        self._of: dict[tuple[str, str], list[Node]] = {}
        self._where = cited.Where(change, ctx.head.lines)

    def _nodes(self, side: str, path: str) -> list[Node]:
        if (side, path) not in self._of:
            nodes = self._sides[side].nodes.values()
            self._of[side, path] = [n for n in nodes if n.file_path == path and n.kind in _STANDS_IN]
        return self._of[side, path]

    def name(self, path: str, line: int | None, side: str = "", last: int = 0) -> str:
        """*side*: "LEFT" for the old file, "RIGHT" for the new one; "" where only the number is known, which can be of both."""

        def holds_all(side: str, path: str) -> list[Node]:
            return [n for n in self._nodes(side, path) if (n.end_line or 0) >= last]

        return self._where.name({"path": path, "line": line, "side": side}, partial(holds_all, "LEFT"), partial(holds_all, ""))

    def fill(self, issues: Iterable[Issue]) -> None:
        """Say it of each issue. The reader's own word counts where the graph is not sure, and only when it stands in that file: it can be "module".
        It says which file is meant as well: the function that only the old one has at this line. What the program found itself has the name of what it is about.
        A second time changes nothing: what was written here is no word of the reader."""
        for issue in issues:
            if issue.source == "graph" and issue.symbol:
                continue
            names = self._where.both(
                {"path": issue.path, "line": issue.line, "side": issue.side}, partial(self._nodes, "LEFT"), partial(self._nodes, "")
            )
            if issue.symbol and issue.symbol == _either(names):
                continue
            word = issue.symbol.strip("`() ").rpartition(".")[2]
            texts = ("\n".join(snap.lines(path)) for snap, path in zip(self._snaps, (issue.path, self._where.old(issue.path)), strict=True))
            known = bool(word) and not _NOTHING.fullmatch(word) and any(_whole_word(word, text) for text in texts)
            if len(names) > 1 and word and [name.rpartition(".")[2] == word for name in names] == [True, False]:
                issue.side = "LEFT"
            issue.symbol = self.name(issue.path, issue.line, issue.side) or (issue.symbol if known else "") or _either(names)

    def fill_places(self, issues: Iterable[Issue]) -> None:
        """Say it of every other place that an issue names, too: in its sentences and in its evidence."""
        for issue in issues:
            issue.what, issue.how, issue.fix = self.said(issue.what), self.said(issue.how), self.said(issue.fix)
            issue.also = [self.said(one) for one in issue.also]
            for cite in issue.evidence:
                cite.symbol = cite.symbol or self.name(cite.path, cite.line, cite.side)

    def fill_rows(self, rows: Iterable[dict[str, Any]]) -> None:
        """The same of the leads and of what was dropped: "symbol" for the place, "in" for the line that decided."""
        for row in rows:
            path, _, line = row["at"].rpartition(":")
            row["symbol"] = row.get("symbol") or self.name(row["path"], row["line"], row.get("side", ""))
            row["in"] = self.name(path, int(line), "RIGHT") if path else ""  # a line that was found there
            for place in row.get("places", ()):
                place["in"] = self.name(*_places_in([place["at"]])[0], "RIGHT")
            row["what"], row["why"] = self.said(row["what"]), self.said(row["why"])

    def said(self, text: str) -> str:
        """The *text*, and behind each place of the project that it names what stands around it, where the text does not say it beside the place."""

        def place(found: re.Match[str]) -> str:
            path, start = self._path_before(text[max(found.start() - self._LONGEST, 0) : found.start()])
            lines = [int(n) for n in re.findall(r"\d+", found[0])]
            name = self.name(path, min(lines), "LEFT" if found["old"] else "", max(lines)) if path else ""
            begins, room = found.start() - start, len(name) + 12  # what a reader sees as one with the place
            said = name and _names_it(name, text[max(begins - room, 0) : begins], text[found.end() : found.end() + room])
            return found[0] if not name or said else f"{found[0]} in {name}"

        return self._LINE.sub(place, text)

    def _path_before(self, text: str) -> tuple[str, int]:
        """The file of the project that the *text* ends with, the longest such path, and how many characters of the text it takes: a folder can
        be called ``[id]`` or ``(open)``, or have a blank in its name."""
        for begins in self._STARTS.finditer(text):
            path = posixpath.normpath(said) if (said := text[begins.end() :]) else ""
            if any(path in snap.files for snap in self._snaps):
                return path, len(said)
        return "", 0


def _checked(said: object, leads: Sequence[Lead], ctx: Context | None, sure: Sequence[Issue] = ()) -> list[dict[str, Any]]:
    """Each of the *leads*, and what the reader *said* of it: "holds" is true at the places where something goes wrong, false where a line of the project
    shows that nothing does, and None where no answer says so. *sure*: what the first of them were made from."""
    out: list[dict[str, Any]] = []
    for n, lead in enumerate(leads, 1):
        path, line = lead.places[0]
        of = {"path": path, "line": line, "side": "", "symbol": ""}
        if n <= len(sure):
            of = {"path": sure[n - 1].path, "line": sure[n - 1].line, "side": sure[n - 1].side, "symbol": sure[n - 1].symbol}
        places = [{"at": f"{path}:{line}", "holds": None} for path, line in lead.places]
        out.append({"n": n, **of, "what": lead.what, "holds": None, "at": "", "why": "", "issue": "", "places": places})
    for n, row, why, (path, line, _code) in _rows_of(said, len(leads), ctx) if ctx is not None else ():
        one, holds, fits = out[n - 1], row.get("holds"), _places_in(row.get("fits"))
        if not isinstance(holds, bool) or not (path or (holds and why)) or not (why or holds):
            continue
        for place in one["places"]:  # one that the answer does not name is wrong like the others: nobody writes down a hundred of them
            place["holds"] = holds and not _is_near(_places_in([place["at"]])[0], fits)
        if holds and path and not any(place["holds"] for place in one["places"]):  # it goes wrong, and somewhere else than the lead says
            one["places"] += [{"at": f"{path}:{line}", "holds": True}]
        one |= {"at": f"{path}:{line}" if path else one["at"], "why": why or one["why"], "issue": str(row.get("issue") or "")}
        _sum_up(one)
    return out


def _sum_up(row: dict[str, Any]) -> None:
    said = [place["holds"] for place in row["places"]]
    row["holds"] = True if True in said else None if None in said else False


def _places_in(said: object) -> list[tuple[str, int]]:
    rows = (
        re.fullmatch(r"[\s`(\[]*(.+?):(\d{1,9})(?!\d).*", str(one), re.DOTALL)
        for one in (said if isinstance(said, list) else [said])
        if one
    )
    return [(posixpath.normpath(row[1]), int(row[2])) for row in rows if row is not None]


def _is_near(at: tuple[str, int], places: Iterable[tuple[str, int]]) -> bool:
    return any(path == at[0] and abs(line - at[1]) <= SAME_PLACE for path, line in places)


_NUMBERED = re.compile(r"^\s*\d+ \| ")  # how the tools show a line: a model can copy it with its number


def _either(names: Sequence[str]) -> str:
    """Where a line number can be of both files, and they say different things, both: the old one's name stands first in *names*."""
    if len(names) < 2 or not any(names):
        return ""
    return f"{names[1]} (before the change: {names[0]})" if all(names) else names[1] or f"{names[0]} (before the change)"


def _that_line(at: str, code: str, ctx: Context) -> tuple[str, int, str]:
    """The place that is meant by *at*, a file and a line, where this *code* stands there or a line or two beside it; else no path."""
    path, _, number = at.strip("` ").rpartition(":")
    if (
        posixpath.normpath(path) not in ctx.head.files
    ):  # in brackets, as the tools write a place; a folder of a project can begin with one, too
        path, _, number = at.strip("`()[] ").rpartition(":")
    first, said = re.match(r"\d{1,9}(?!\d)", number), code.split("\n")[0]
    wanted = {" ".join(one.split()) for one in (said, _NUMBERED.sub("", said)) if re.search(r"\w", one)}
    if not path or first is None or not wanted:
        return "", 0, ""
    path, lines = posixpath.normpath(path), ctx.head.lines(posixpath.normpath(path))
    near = sorted(range(int(first[0]) - SAME_PLACE, int(first[0]) + SAME_PLACE + 1), key=lambda n: abs(n - int(first[0])))
    there = next((n for n in near if 0 < n <= len(lines) and " ".join(lines[n - 1].split()) in wanted), 0)
    return (path, there, lines[there - 1].strip()) if there else ("", 0, "")


def _effort(model: str) -> list[str]:
    return [] if model == CODEX_MODEL else [f'model_reasoning_effort="{EFFORT}"']


def _keep(out: Path | None, name: str, text: str) -> None:
    if out is not None:
        out.mkdir(parents=True, exist_ok=True)
        (out / name).write_text(text)


CUT = "its answer is cut off or broken, and what is finished of it is here"


def _late_questions(calls: Collection[dict[str, Any]]) -> str:
    """Why an agent does not have all that it asked for; "" where it has."""
    late = [call["used_up"] for call in calls if "used_up" in call]
    names = dict.fromkeys(shortly(asked_as(call)) for call in unheard(calls))
    said = [f"it never got the answer to {name}, which was not ready in time" for name in names]
    if late:
        gone, count = " and ".join(dict.fromkeys(late)), len(late)
        was = "was" if gone in (ROOM, COST) else "were"
        said.insert(0, f"{gone} {was} used up, with {count} question{'s' if count > 1 else ''} still open")
    return "; ".join(said)


def _how_it_ended(exc: Exception, had: bool) -> str:
    """How a run of the model ended, and why. *had*: it had handed in something by then, which is here."""
    if isinstance(exc, UnreadAnswer):
        apart(exc)
        return f"its answer could not be read{', and what it had handed in by then is here' if had else ''}: the error output has more"
    by_then = f"before it had {'written its answer, and these it had by then' if had else 'handed in anything'}"
    if is_a_stop(exc):
        return f"{exc.ended} {by_then}. {exc.why}"
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"its time was over {by_then}"
    return f"{exc.ended if isinstance(exc, WasEnded) else 'it ended'} {by_then}: {apart(exc)}"


class _Finished(NamedTuple):
    text: str
    cut: bool
    parsed: dict[str, object]
    whole: bool = False


def _finished(answer: str) -> _Finished:
    """Read the answer and record whether it was a whole, standalone list of issues."""
    text = as_json(answer)
    exact = _exact_answer_object(text) if text == answer else None
    if exact is not None and isinstance(exact.get("issues"), list):
        return _Finished(answer, False, exact, True)
    is_half = closes_a_row(text)
    parsed = _answer_object(answer)
    if not is_half and isinstance(parsed.get("issues"), list):
        return _Finished(answer, False, parsed)
    text, is_all = repaired(text)
    said = object_of(text) or {}
    if said.keys() & {"leads", "issues"}:
        normalized: dict[str, object] = {"issues": [], **said}
        return _Finished(Reply(json.dumps(normalized), getattr(answer, "use", Use(""))), not is_all, normalized)
    if is_half:
        raise UnreadAnswer("its answer is cut off before anything in it is finished")
    return _Finished(answer, False, parsed)  # it is no answer to the question


def _opened(report: Report, calls: Iterable[dict[str, Any]]) -> list[tuple[str, str, int, int]]:
    """What the reader asked context for, outside of the lines that the change touches: as it asked for it, with its file, first and last line."""
    ctx, out = report.context, dict[str, tuple[str, str, int, int]]()
    assert ctx is not None
    for call in calls:
        not_shown = set(call.get("not_shown", ()))
        said = call["args"].get("symbol") if call["tool"] == "context" and (call["in_time"] or not_shown) else None
        for name in dict.fromkeys(said if isinstance(said, list) else [said] if said else []):
            if name in not_shown:
                continue
            place = named_place(ctx.hix, str(name))
            sid = None if place else graph_tools.resolve(ctx.hix, str(name).strip())[0]
            if place and (given := lines_given(ctx.hix, *place)):
                path, (first, last) = place[0], given
            elif sid is not None and ctx.hix.nodes[sid].start_line:
                path, (first, last) = ctx.hix.nodes[sid].file_path, span(ctx.hix.nodes[sid])
            else:
                continue
            if not any(first <= n <= last for n in ctx.added_by_file.get(path, ())):
                out.setdefault(f"{path}:{first}", (str(name), path, first, last))
    return list(out.values())


def _names_it(name: str, before: str, behind: str) -> bool:
    """Whether the function *name* stands right beside a place: ``total (shop/cart.py:12)``, ``shop/pay.py:6 in pay``. Any word farther away can be
    an ordinary one: "the total is wrong at shop/cart.py:12"."""
    word = "|".join(map(re.escape, (name, name.rpartition(".")[2])))
    return bool(
        re.search(rf"(?<!\w)(?:{word})(?:\(\))?[\s`(\[,:]*$", before) or re.match(rf"[\s`(\[,:]*(?:in[\s`]+)?(?:{word})(?!\w)", behind)
    )


def _whole_word(name: str, pattern: str) -> bool:
    """Whether a search was for this name, or for a member's own one, and not for a longer word that has it inside."""
    return any(re.search(rf"(?<!\w){re.escape(word)}(?!\w)", pattern) for word in (name, name.rpartition(".")[2]))


def say(step: str) -> None:
    """A sign of life for whoever waits: a line for each step. The last line is the reason, where there is no answer."""
    print(step, file=sys.stderr, flush=True)


def _end_with_the_input() -> None:
    """When the input is closed, nobody waits any more."""
    while os.read(0, 64):  # not through sys.stdin: Python cannot end while a thread waits in there
        pass
    os.kill(os.getpid(), signal.SIGTERM)


NOT_MEANT = "nobody has looked whether the author means one of the points, so all are here"


def _without_what_was_handed_in_as_meant(found: Flows, ctx: Context, says: str) -> None:
    """Take out what the agent handed in with the words of the author, where these stand in the change or in *says*, its description. Nobody is asked."""
    new = [issue for issue in found.issues if issue.meant and not issue.older]
    try:
        meant = on_purpose.as_handed_in(ctx, new, says)
    except Exception as exc:  # noqa: BLE001 -- told, and every point stands
        found.notes.append(f"{NOT_MEANT} ({type(exc).__name__}: {exc})")
        return
    _leave_out(found, new, meant)


def _leave_out(found: Flows, new: Sequence[Issue], meant: Mapping[int, on_purpose.Words]) -> None:
    for n, one in meant.items():
        found.dropped.append(new[n].to_dict() | {"by": BY_THE_AUTHOR, "at": one.at, "in": "", "why": one.written or one.text})
    gone = {id(new[n]) for n in meant}
    found.issues = [issue for issue in found.issues if id(issue) not in gone]


def statements_of(found: Flows) -> list[Issue]:
    """What the findings say, one by one: a finding that several are has as many."""
    return [one for issue in found.issues for one in issue.parts or [issue]]


def named_by_the_reader(statements: Sequence[Issue], report: Report, says: str) -> dict[int, on_purpose.Words]:
    """The author's words that the *statements* were handed in with, by their place in the list, where these stand in the change or in *says*, its description."""
    new = {n: one for n, one in enumerate(statements) if one.meant and not one.older}
    if report.context is None or not new:
        return {}
    return {[*new][n]: words for n, words in on_purpose.as_handed_in(report.context, [*new.values()], says).items()}


def look_around(report: Report, issues: Sequence[Issue]) -> None:
    """What stands around each place that the *issues* name."""
    if issues and report.context is not None:
        around = _Around(report.context, report.change)
        around.fill(issues)
        around.fill_places(issues)


def leave_out_statements(found: Flows, report: Report, statements: Sequence[Issue], meant: Mapping[int, on_purpose.Words]) -> None:
    """Take out those of the *statements* of the findings that are *meant*, by their place in the list. What is left of a finding that several are is put together by the function
    that made one of them: with their own words and grade."""
    gone, left = {id(statements[n]) for n in meant}, list[Issue]()
    for issue in found.issues:
        parts = issue.parts or [issue]
        rest = [one for one in parts if id(one) not in gone]
        if not rest:
            continue
        says = "; ".join(dict.fromkeys(one.author_says for one in rest if one.author_says))
        if len(rest) < len(parts):
            issue = reduce(as_one, rest)
            look_around(report, [issue])
        issue.author_says = says
        left.append(issue)
    for n, one in meant.items():
        by = {"by": BY_THE_AUTHOR, "at": one.at, "in": "", "why": one.written or one.text} | ({"rule": one.rule} if one.rule else {})
        if (row := statements[n].to_dict() | by) not in found.dropped:  # two readers can say the same in the same words
            found.dropped.append(row)
    found.issues = severity.worst_first([*(one for one in left if not one.older), *(one for one in left if one.older)])


def _joined(
    read: Read,
    whole: Whole,
    second: Flows,
    sure: list[Issue],
    report: Report,
    open_: Sequence[str],
    problems: list[str],
    notes: Sequence[str],
) -> Flows:
    """What the review says: what the reader found, the worst first; and of what the program is certain of, *sure*, that which he confirmed. *second*: what the runs gave, its
    first leads those of *sure*. *open_*: why there can be more. *problems*, *notes*: what nobody has read."""
    ctx, out = (
        report.context,
        Flows(
            second.issues,
            [],
            0.0,
            0,
            second.uses,
            first=read.said(),
            answer=second.answer,
            problems=problems,
            unread=read.scope_unread() | read.unread | whole.unread,
        ),
    )
    if ctx is not None:
        around = _Around(ctx, report.change)
        around.fill([*sure, *second.issues])
        out.leads = second.leads
        # the model was shown every place; whoever reads the review gets as many of them as of a finding
        asked = [(replace(issue, evidence=issue.evidence[:IN_A_REPORT]), row) for issue, row in zip(sure, second.leads, strict=False)]
        out.certain = [issue for issue, row in asked if row["holds"]]
        out.unanswered = [issue for issue, row in asked if row["holds"] is None]
        out.dropped = [
            issue.to_dict() | {"by": "code-intel", "at": row["at"], "why": row["why"]} for issue, row in asked if row["holds"] is False
        ]
        out.issues = severity.worst_first([*(one for one in second.issues if not one.older), *(one for one in second.issues if one.older)])
        out.calls, out.left, out.looked, open_ = second.calls, second.left, second.looked, [*open_, *second.open]
    out.notes = [*read.scope_notes(), *notes, *_apart(out.dropped, out.leads, ctx, report.change)]
    if ctx is not None:
        _Around(ctx, report.change).fill_places([*out.issues, *out.certain])
    not_whole = unread_notices(whole.unread)
    out.open = list(dict.fromkeys([*out.first, *open_, *problems, *not_whole]))
    return out


def _apart(dropped: list[dict[str, Any]], leads: list[dict[str, Any]], ctx: Context | None, change: str) -> list[str]:
    """A note for each point and lead that is no issue: what a line of the project disproves, and what nobody checked."""
    open_ = [(row, [place["at"] for place in row["places"] if place["holds"] is None]) for row in leads]
    # nobody has looked at these, however sure the graph is
    unchecked = [row | {"what": row["what"].replace("does not fit `", "may not fit `"), "at": "", "open": at} for row, at in open_ if at]
    said_of = {"left out after a look at the project": dropped, "noticed by the graph, not checked": unchecked[:_NOTED]}
    notes = [
        f"{how}: {_at_line(row)} {row['what']}"
        + (f" ({', '.join(at)})" if (at := [one for one in row.get("open", ()) if one != _at_line(row)]) else "")
        + (f" But: {row['why']} ({row['at']})" if row.get("at") else "")
        for how, rows in said_of.items()
        for row in rows
    ]
    if (more := len(unchecked) - _NOTED) > 0:
        notes.append(f"noticed by the graph, not checked: {more} more (--format json: stats.with_graph.leads)")
    if ctx is None:
        return notes
    around = _Around(ctx, change)
    around.fill_rows([*leads, *dropped])
    return [around.said(note) for note in notes]


def _at_line(row: dict[str, Any]) -> str:
    return row["path"] + (f":{'b' if row.get('side') == 'LEFT' else ''}{row['line']}" if row["line"] else "")


class Unread(Exception):
    """Nobody read the pull request: why, for each that was asked, and what the program noticed, which nobody checked: as *leads* and as *notes*. *spent*: what it took."""

    def __init__(
        self,
        why: Sequence[Exception],
        leads: list[dict[str, Any]],
        notes: list[str],
        spent: Sequence[Use] = (),
        examined: dict[str, Any] | None = None,
        *,
        unread: dict[str, str] | None = None,
    ) -> None:
        # 600 characters can be the service's, behind up to 300 of ours
        super().__init__("; ".join(dict.fromkeys(why_it_ended(one)[:1000] for one in why)))
        self.leads, self.notes, self.spent, self.examined = leads, notes, spent, examined
        self.unread = unread or {}


def main(
    argv: list[str] | None,
    run: Callable[..., Flows],
    ask: Callable[..., list[str]],
    loading: Loading = nullcontext,
) -> None:
    """The command of a review. *run*: makes it; *ask*: its questions, which nobody is asked then (both: :mod:`code_intel.review.one_reader`).
    *loading*: see :func:`graphs`."""
    ap = argparse.ArgumentParser(prog="python -P -m code_intel.review.one_reader")
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--base", required=True)
    ap.add_argument("--head", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--says", type=Path, help="a file with what the author writes about the change")
    ap.add_argument("--source", help="where that stands: then it is checked against the change, too")
    ap.add_argument("--seconds", type=int, default=SECONDS, help="how long the graph answers the model")
    ap.add_argument("--effort", choices=("low", "medium", "high", "xhigh"), help=f"how long the model thinks ({EFFORT})")
    ap.add_argument("--cache", type=Path)
    ap.add_argument("--out", type=Path, help="a folder for the questions, the answers, the calls and the events")
    ap.add_argument("--question-only", action="store_true", help="print the questions and ask nobody")
    ap.add_argument("--checks-only", action="store_true", help="print what code-intel's own checks say of the change and ask nobody")
    ap.add_argument(
        "--no-checks", action="store_true", help="leave out what code-intel's own checks say of the change, and do not wait for them"
    )
    ap.add_argument(
        "--rules-off",
        action="append",
        default=[],
        metavar="RULE",
        help="a rule whose findings the agent does not get to check (repeatable)",
    )
    ap.add_argument("--strict", action="store_true", help="ask nobody where the graph lacks a changed file")
    ap.add_argument(
        "--decider",
        type=json.loads,
        default=[],
        metavar="JSON",
        help="leave out what the author has said already: their words become rules, and this command, a list of words, holds each finding against them",
    )
    ap.add_argument("--stays", action="store_true", help="go on when the standard input is closed")
    args = ap.parse_args(argv)
    if args.effort:
        globals()["EFFORT"] = args.effort  # of this program, which makes one review

    try:
        with scratch_folder():  # from here on a stop is an exit: it ends the model's program, too, and removes each folder
            if not sys.stdin.isatty() and not args.stays:
                threading.Thread(target=_end_with_the_input, daemon=True).start()
            says = args.says.read_text(errors="replace") if args.says is not None else ""
            repo, base, head, model = top_of(args.repo.resolve()), args.base, args.head, args.model
            if args.question_only:
                print("\n".join(ask(repo, base, head, model, says=says, cache=args.cache, rules_off=args.rules_off)), end="")
                return
            if args.checks_only:
                # without a context: what was open is taken back by now
                with graphs(repo, base, head, args.cache, loading=loading) as (report, _):
                    words = parse(says, args.source) if args.source is not None else None
                    print(
                        json.dumps({"examined": examined(report, words, args.rules_off) if report.context is not None else None}),
                        flush=True,
                    )
                return
            more = {"seconds": args.seconds, "out": args.out, "strict": args.strict, "source": args.source, "rules_off": args.rules_off}
            more |= {"with_checks": not args.no_checks, "decider": args.decider}
            found = run(repo, base, head, model, says=says, cache=args.cache, loading=loading, **more)
    except Exception as exc:
        why = str(exc) if isinstance(exc, Unread) else f"{type(exc).__name__}: {exc}"[:600]
        if isinstance(exc, Unread):
            nothing = Flows([], [], 0.0, 0, [], why, 0, [why], leads=exc.leads, notes=exc.notes, examined=exc.examined, unread=exc.unread)
            print(json.dumps(nothing.to_dict() | {"spent": [asdict(use) for use in exc.spent]}), flush=True)
        print(why, file=sys.stderr)
        raise SystemExit(2) from exc
    print(json.dumps(found.to_dict()))


if __name__ == "__main__":
    print("a review by Codex with the code graph is made by python -P -m code_intel.review.one_reader", file=sys.stderr)
    raise SystemExit(2)
