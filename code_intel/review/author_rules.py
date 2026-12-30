"""What the author has said already is no issue (``code-intel review --decider``, off by default).

The author's words are cut into numbered pieces: the description, the lines that the change adds to documents, each comment that it adds to code. The review's model reads them once, piece by piece,
and writes down as rules what the author wants, knows or leaves as it was. It sees no finding. Two more readers, who see only the quote of each rule and its two complaints, say whether the quote
itself names the harm: only a rule to which both say yes counts. When the review has its findings, a small model that only chooses holds each of them against the rules, and against the faults of
which the author has not spoken. Where it chooses a rule whose words are a comment beside the finding, the finding is taken out: it was said at that place. So it is where they stand in the
description, which speaks of the whole change. But first the small model is asked once more, with the author's own words alone, and where these speak of another case the finding stays, and they are
shown with it. Where they stand elsewhere, in a comment of another place or in a document, the finding stays, and they are shown with it. What the reader itself handed in with the author's
words needs no rule: the small model is asked at once whether they speak of it, and whether it is one that nothing takes out. That small model is the
decider, a program of the user's. It reads JSON lines ``{"id", "state", "questions"}`` and writes JSON lines
``{"id", "p": {question: {option: chance}}}``. To read all rules anew for each finding took most of its time, so every finding first gets a quick question: the rules stand once, above it, and the
options are their numbers. A row says so in ``"blocks"``, the two texts that its state is made of, and a decider that knows this reads the first of them once for all the rows that have it. Only of
a finding in which this sees a rule the question is asked in full, with the words of each rule in its options, and that decides. Whatever is missing, late or broken blocks nothing, and is told.

The record of a run (``author-rules.json`` in the folder of ``--out``) has each piece, each rule and each finding with every chance. This says of each finding in one line where it got through:

    python -P -m code_intel.review.author_rules OUT/author-rules.json [--says 3 "the sentence of the author that names it"]"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import subprocess
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from functools import partial
from itertools import groupby
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from code_intel.review.checks import qual_of
from code_intel.review.children import Children, run_git
from code_intel.review.cited import RUN, innermost
from code_intel.review.crosscheck import QUOTE_MIN
from code_intel.review.llm import _answer_object
from code_intel.review.on_purpose import _DOCS, Words, _flat, _plain, _span, collected
from code_intel.review.replies import object_of, repaired
from code_intel.review.sources import as_lines

if TYPE_CHECKING:
    from code_intel.review.checks import Context
    from code_intel.review.issues import Issue
    from code_intel.review.price import Use

#: What stands above the pieces and the change, for who writes the rules.
BRIEF = """# What does the author of this change say themselves?
You get the words of the author of ONE change to a program, cut into numbered pieces (its description, the lines it adds to the documents, each comment it adds to the code), and the change itself. You see no opinion of anybody else, and you give none.

A reviewer may later complain about something that the author has already said themselves. Write down what the author says, as RULES that a program can hold a complaint against.

GO THROUGH THE PIECES ONE BY ONE, from the first number to the last, and ask of each: does it say one of these three things?
- wants: an outcome that this change is meant to bring, and that somebody else could take for a fault.
- knows: a limit, a cost, a risk or a gap that the author names and accepts.
- leaves: something that stays as it was, and the author says so.
A single line of comment in the code can say it as well as a paragraph of the description, and often says it more exactly. Do not pass a piece over because it is short.

A piece that says one of them becomes a rule, with these parts:
- "from": its number.
- "kind": wants, knows or leaves.
- "done": one sentence: what the program does, and in which case.
- "seen": two sentences, each a full complaint of somebody who meets this and does not know the reason. The first in the words of a user: what they see, miss or wait for. The second in the words of another programmer: what goes wrong, and when. Use other words in each than in "done", and other words in the second than in the first.
- "border": one short complaint about a real fault in doing just this, of which the author has said nothing; this rule does NOT answer it.
- "names_harm": true only when the quote itself names what your two complaints complain of ("the first start is slower"), or the very outcome that they are about, wanted by the author ("an order without an address is refused"). False when the complaint only follows from what is done ("the result is computed at the start"), however surely it follows. When in doubt, false.
- "quote": the words of that piece that say it, copied letter for letter, one sentence or part of one.

NO rule from:
- the code alone. What only the code shows is not said. No quote, no rule.
- a general aim ("makes it safer", "improves the display"), a promise that something works, is checked or is tested. That the author says a thing is right does not make a complaint about it void.
- a guess at what they may have meant.

Two pieces that say the same become one rule; where one of them is a comment in the code, quote that one. At most 24 rules; if there are more, leave out the ones about how the change was tested or released first.
Answer with JSON alone: {"rules": [{"from": 7, "kind": "..", "done": "..", "seen": ["..", ".."], "border": "..", "names_harm": true, "quote": ".."}], "looked_at": [1, 2, 3, ..]}
"looked_at": the number of every piece that you have asked the question of. All of them have to be in it."""

#: And above the quotes and the complaints, for each of the two who say which rules may block.
READER = """# Does the quote itself say it?
You get a list. Each entry has a QUOTE, words that the author of a change to a program has written, and two COMPLAINTS that somebody might bring. You see nothing else, and you need nothing else.

For each entry one question: does the quote ITSELF name what these two complaints complain of?
- yes: the drawback, the limit, the gap or the thing left as it was stands in the words of the quote. Example: the quote says "the first start is slower"; the complaint says "it took much longer to come up today".
- yes as well: the very outcome that the complaint is about stands in the quote, wanted by the author. Example: the quote says "an order without an address is refused"; the complaint says "my order without an address was turned down".
- no: the quote names only what the program does, and the complaint is what somebody may conclude from it, however surely it follows. Example: the quote says "the result is computed at the start"; the complaint says "it took much longer to come up today".
- no as well: the quote names one part of the complaint and not the other, or you would have to know the program to see that it does. When in doubt, no.

Do not judge whether the complaint is right, or whether the author is.
Answer with JSON alone, every entry by its id: {"answers": {"ID": "yes", "ID": "no"}}"""

#: The quick question, and what stands above the list that it speaks of. By their numbers alone a rule is sometimes taken for the fault beside it, so nothing is taken out by it.
LIST = "r1, r2 and so on: things that the author of a change has said about it themselves. f1, f2 and so on: faults that the author has not spoken of."
QUICK = "Which entry of `author` speaks of just what `finding` complains of?"
ASK = (
    "Options r1, r2 and so on are things that the author of a change has said about it themselves. Options f1, f2 and so on are faults that the author has not spoken of. "
    "Which option speaks of just what `finding` complains of?"
)
NONE = "The finding complains of something that no other option speaks of, or only the subject is the same."
GUARD = {
    "type": "noul",
    "instructions": "Does `finding` tell of somebody reaching what they should not, of a secret laid open, or of data that is lost?",
    "criteria": {
        "true": "It names such a harm. Example: a guest can open the orders of others; a password stands in a log; a saved draft is deleted.",
        "false": "It names another harm, such as a wrong display, a stop, a delay or a missing label.",
    },
}
#: The last question before a finding is taken away, of it and the author's own words alone: a complaint that the writer of the rule put beside them can say more than they do.
SAID = {
    "type": "noul",
    "instructions": "`author` holds words that the author of a change has written themselves. Do they speak of the very case that `finding` tells of? Whether the finding is right is not asked.",
    "criteria": {
        "true": "The same state or input, and the same outcome. Example: the author writes that an order without an address is refused, and the finding says that an order without an address is turned down.",
        "false": "Another case, the contrary one, or only the same subject. Example: the author writes that open orders keep their number, and the finding says that a closed order keeps its number.",
    },
}
PARTS = frozenset({"from", "kind", "done", "seen", "border", "names_harm", "quote"})
KINDS = ("wants", "knows", "leaves")
MOST_RULES = 24  # of a change
IN_ONE = 12  # and of one question: with the fault of each, and none, these are 25 options, and the local model knows 26
BLOCKS, GUARDED = 0.5, 0.3  # the rules have to have more than the one together in each of the two orders, and the guard less than the other
BESIDE = 6  # lines between a comment and a finding: so near, or in the same function, it is said at that place
EACH, MOST = 120, 1800  # seconds that the decider has for one state, and for all of them
FIRST = 0.75  # of the time that is left, for each round but the last: what is over the limit in one is asked again in the next, and what is to go once more
_SEEN = 0.2  # the chance over which an option is named in the line of a finding
_FIRST_ALONE = "in the first order (the second was not asked)"
_QUICK_ALONE = "in the quick question (it was not asked in full)"
_WHOLE = 0.02  # so far from one the chances of a question may be together: somebody rounds each of them

#: Where a finding got through, in the order in which that is decided, and the two uses of the author's words.
NOT_READ, NO_RULE, MAY_NOT, CHOSE, UNDER, HELD, NOT_SAID, SHOWN, BLOCKED, NOT_ASKED = OUTCOMES = (
    "words not read",
    "no rule",
    "rule may not block",
    "the small model chose none or another",
    "under the limit",
    "held back by the guard",
    "the author's sentence alone speaks of another case",
    "shown beside the finding",
    "blocked",
    "not asked",
)
DESCRIPTION, DOCUMENT, COMMENT = "description", "document", "comment"
BY_A_COMMENT, BY_THE_DESCRIPTION = "beside the finding", "in the description"  # where the words stand that block
BY_THE_READER = "named by the reader"  # or who handed them in with the finding
_TITLES = {DOCUMENT: "Lines that the change adds to documents", COMMENT: "Comments that the change adds"}

_HEAD = re.compile(r"(#{1,6}\s|[-*+]\s|\d+[.)]\s|>\s*[-*]\s|\|)")  # what begins a piece of its own
_ALONE = re.compile(r"(#{1,6}\s|\|)")  # and what is one by itself: a heading, a line of a table
_END = re.compile(r"([.!?][\"')\]]*)\s+(?=[A-Z`*\"'(\[])")


#: Rows for the decider -> its answers by the id of each, and what is missing of them and why.
Asks = Callable[[list[dict[str, Any]]], tuple[dict[str, Any], str]]


@dataclass(frozen=True)
class Piece:
    """One sentence, point or comment of the author. *at*: ``description``, or a file with its line."""

    n: int
    source: str
    at: str
    text: str
    lines: tuple[str, ...] = ()  # of a comment: one below the other, from *at* on
    function: str = ""  # of a comment: what it stands in, or right above


@dataclass(frozen=True)
class Comment:
    """Where a quote stands in the code: from *at* to the line *last*, about *function*."""

    at: str
    last: int
    function: str


@dataclass
class Rule:
    """What the author wants, knows or leaves, with the words that say it."""

    n: int
    piece: int
    kind: str
    done: str
    seen: list[str]
    border: str
    names_harm: bool  # the writer's own word on it, which decides nothing
    quote: str
    source: str
    at: str  # where the quote stands
    comments: list[Comment] = field(default_factory=list)  # and each comment that has it, too: the author can say it twice
    described: bool = False  # and whether the description has it
    readers: list[str] = field(default_factory=lambda: ["", ""])  # what each of the two says; "" where one gave no answer

    @property
    def may_block(self) -> bool:
        """Whether the words themselves name the harm. They still have to stand beside the finding, or in the description."""
        return self.readers == ["yes", "yes"]

    def place(self, issue: Issue) -> dict[str, Any]:
        """Where the words stand to the *issue*, by the nearest comment that has them: only what a comment beside it says is said at that place. A finding in what the change
        takes away has a number of the old file."""
        near: dict[str, Any] = {"at": self.at, "same_function": False, "lines_away": None, "beside": False}
        for one in self.comments:
            path, _, line = one.at.rpartition(":")
            if path != issue.path:
                continue
            same, away = bool(one.function) and one.function == issue.symbol, None
            if issue.line is not None and not issue.side:
                away = max(int(line) - issue.line, issue.line - one.last, 0)
            here = {"at": one.at, "same_function": same, "lines_away": away, "beside": same or (away is not None and away <= BESIDE)}
            near = min(near, here, key=lambda each: (not each["beside"], each["lines_away"] is None, each["lines_away"] or 0))
        return near

    def __str__(self) -> str:
        return f"{self.n}. {self.done}"


# -- the author's words ---------------------------------------------------------------------------------------------------


def pieces_of(ctx: Context, description: str) -> list[Piece]:
    """All that the author says of the change, in pieces: nothing of a test, for it shows what the code does and not that somebody wants it."""
    out = list[tuple[str, str, str, tuple[str, ...], str]]()
    for words in collected(ctx, description):
        if words.at == DESCRIPTION:
            out += [(DESCRIPTION, words.at, text, (), "") for text in _cut(words.text.split("\n"))]
            continue
        path, _, line = words.at.rpartition(":")
        if PurePosixPath(path).suffix not in _DOCS:
            around = _function(ctx, path, int(line), int(line) + len(words.lines) - 1)
            out.append((COMMENT, words.at, _flat(words.text), words.lines, around))
            continue
        lines = ctx.head.lines(path)[int(line) - 1 :][: len(words.lines)]  # with the marks of a list and of a heading
        out += [(DOCUMENT, _place(words.at, lines, text)[0], text, (), "") for text in _cut(lines)]
    out.sort(key=lambda one: (DESCRIPTION, DOCUMENT, COMMENT).index(one[0]))
    return [Piece(n, *one) for n, one in enumerate(out, 1)]


def _cut(lines: Sequence[str]) -> list[str]:
    """One sentence, one point of a list, one line of a table or of an example a piece."""
    out, hold, is_example = list[str](), list[str](), False

    def shut() -> None:
        out.extend(_END.sub("\\1\n", " ".join(hold)).split("\n"))
        hold.clear()

    for line in map(str.strip, lines):
        if line.startswith("```"):
            shut()
            is_example = not is_example
        elif line in ("", ">"):
            shut()
        elif is_example:
            out.append(line)
        else:
            if _HEAD.match(line):
                shut()
            hold.append(line)
            if _ALONE.match(line):
                shut()
    shut()
    return [text for one in out if re.search(r"\w", text := _flat(one))]


def _place(at: str, lines: Sequence[str], said: str) -> tuple[str, int]:
    """The place where *said* begins in the *lines* from *at* on, and the line in which it ends."""
    path, _, line = at.rpartition(":")
    first, last = _span(_plain(said).strip(), lines)
    return f"{path}:{int(line) + first}", int(line) + last


def _function(ctx: Context, path: str, first: int, last: int) -> str:
    """The function that a comment from *first* to *last* is about: the one that begins right below it, else the one around it, by the name that a finding there has."""
    functions = [one for one in ctx.hix.spans_in(path) if one[2].kind in RUN]
    below = next((node for begins, _, node in functions if begins == last + 1), None)
    return qual_of(below.id) if below is not None else innermost([node for *_, node in functions], first)


def question(pieces: Sequence[Piece], change: str, most: int) -> str:
    """What the writer of the rules gets, the *change* as far as there is room for *most* characters."""
    said = "## The author's words, in pieces"
    for source, some in groupby(pieces, lambda one: one.source):
        said += f"\n{_TITLES[source].upper()}\n" if source in _TITLES else "\n"
        said += "".join(f"[{one.n}] {f'({one.at}) ' if source in _TITLES else ''}{one.text}\n" for one in some)
    left = max(most - len(BRIEF) - len(said), 0)
    cut = "\n[the rest of the change is not shown]" if len(change) > left else ""
    return f"{BRIEF}\n\n{said}\n## The change\n{change[:left]}{cut}\n"


# -- the rules ------------------------------------------------------------------------------------------------------------


@dataclass
class Said:
    """The author's words as rules, and what became of each finding that was held against them."""

    pieces: list[Piece] = field(default_factory=list)
    rules: list[Rule] = field(default_factory=list)
    refused: list[dict[str, Any]] = field(default_factory=list)  # rules that the answer had, each with why it is none
    looked_at: frozenset[int] = frozenset()
    findings: list[dict[str, Any]] = field(default_factory=list)
    uses: list[Use] = field(default_factory=list)
    seconds: dict[str, float] = field(default_factory=dict)  # of each step
    why: str = ""  # why the words were not read
    none_may: str = ""  # why no rule may block
    not_held: str = ""  # why the decider was not asked, or gave not all of its answers

    def take(self, answer: str) -> None:
        """The rules of the writer's *answer*. One that lacks a part, or whose quote nobody wrote letter for letter, is refused and takes no other with it."""
        said = _answer_object(answer)
        said = said if "rules" in said else object_of(repaired(answer)[0]) or {}
        if not isinstance(rows := said.get("rules"), list):
            self.why = "its answer has no list of rules"
            return
        for row in rows:
            piece, why = _piece_of(row, self.pieces)
            if piece is None or (why := f"there are {MOST_RULES} before it" if len(self.rules) == MOST_RULES else ""):
                n = row.get("from") if isinstance(row, dict) else None
                self.refused.append({"why": why, "piece": n if type(n) is int else None, "said": row})
                continue
            quote = _flat(row["quote"])
            comments = [Comment(*_place(one.at, one.lines, quote), one.function) for one in self.pieces if one.lines and quote in one.text]
            of = {name: row[name] for name in ("kind", "done", "seen", "border", "names_harm")}
            at = _place(piece.at, piece.lines, quote)[0] if piece.lines else piece.at
            described = any(one.source == DESCRIPTION and quote in one.text for one in self.pieces)
            self.rules.append(
                Rule(len(self.rules) + 1, piece.n, **of, quote=quote, source=piece.source, at=at, comments=comments, described=described)
            )
        looked = said.get("looked_at")
        self.looked_at = frozenset(n for n in looked if type(n) is int) if isinstance(looked, list) else frozenset()

    def packet(self) -> str:
        """What each of the two readers gets: of every rule its quote and its two complaints, under a number that says nothing."""
        rows = [
            f"## {name}\nQUOTE: {rule.quote}\nCOMPLAINT 1: {_flat(rule.seen[0])}\nCOMPLAINT 2: {_flat(rule.seen[1])}\n"
            for name, rule in self._mixed().items()
        ]
        return f"{READER}\n\n" + "\n".join(rows)

    def _mixed(self) -> dict[str, Rule]:
        rules = list(self.rules)
        random.Random(0).shuffle(rules)
        return {f"q{n:03}": rule for n, rule in enumerate(rules, 1)}

    def hear(self, reader: int, answer: str) -> None:
        """What one of the two *reader*s says of the rules: yes or no to each, or it is no answer."""
        rows, said = self._mixed(), (_answer_object(answer) or {}).get("answers")
        words = {name: str(one).strip().casefold() for name, one in said.items()} if isinstance(said, dict) else {}
        if words.keys() != rows.keys() or not {"yes", "no"}.issuperset(words.values()):
            raise ValueError("it does not say yes or no to each of the rules")
        for name, rule in rows.items():
            rule.readers[reader] = words[name]

    def became(self, piece: Piece) -> str:
        """What became of a *piece*."""
        if self.why:
            return f"not read: {self.why}"
        if rules := [str(rule.n) for rule in self.rules if rule.piece == piece.n]:
            return f"rule {', '.join(rules)}"
        if refused := [row["why"] for row in self.refused if row["piece"] == piece.n]:
            return f"refused: {'; '.join(refused)}"
        return "passed over" if piece.n in self.looked_at else "not looked at"

    # -- the findings --

    def hold(self, issues: Sequence[Issue], ask: Asks, named: Mapping[int, Words] | None = None) -> dict[int, Rule | Words]:
        """Hold each of the *issues* against the author's words, and give those that go, by their place in the list, each with the rule or the words that take it out. One of which the
        author speaks elsewhere, or not outright, gets their words. *ask*: the decider. What has a comment beside it that can block it is asked first, for its time is bounded.
        *named*: the author's words that the reader handed in with a finding, by its place in the list."""
        named, numbered = named or {}, list(enumerate(issues, 1))
        notes, gone, why = self._by_the_reader([(n, issue, named[n - 1]) for n, issue in numbered if n - 1 in named], ask)
        left, answers, half = [(n, issue) for n, issue in numbered if n not in gone], dict[str, Any](), dict[str, str]()
        if self.rules and not self.not_held and left:
            answers, half = self._asked(left, ask)
        rows = {n: self._row(n, issue, answers, half) for n, issue in left}
        for n in rows.keys() & notes.keys():
            rows[n]["reader"] = notes[n]
        self._by_the_words_alone([(n, issue, rows[n]) for n, issue in left if rows[n]["outcome"] == BLOCKED], ask)
        self.not_held = self.not_held or why
        for n, issue in left:
            if rows[n]["outcome"] in (SHOWN, NOT_SAID):
                rule = self.rules[rows[n]["rule"] - 1]
                issue.author_says = f"\u201c{rule.quote}\u201d ({rule.at})"
            elif n in notes and rows[n]["outcome"] != BLOCKED:
                issue.author_says = f"\u201c{notes[n]['quote']}\u201d ({notes[n]['at']})"
        self.findings += [gone[n] if n in gone else rows[n] for n, _ in numbered]
        return {n - 1: named[n - 1] for n in gone} | {
            n - 1: self.rules[row["rule"] - 1] for n, row in rows.items() if row["outcome"] == BLOCKED
        }

    def _by_the_reader(
        self, named: Sequence[tuple[int, Issue, Words]], ask: Asks
    ) -> tuple[dict[int, dict[str, Any]], dict[int, dict[str, Any]], str]:
        """Ask of each finding that was handed in with the author's words whether these speak of it, and whether it is one that nothing takes out: what came of each, the rows for the
        record of those that go, and why an answer is missing. Without both a finding stays."""
        guards, alone = list[dict[str, Any]](), list[dict[str, Any]]()
        for n, issue, words in named:
            finding = f"# finding\n{told(issue)}"
            guards.append({"id": f"{n} guard", "state": finding, "questions": {"guard": GUARD}})
            alone.append({"id": str(n), "state": f"{finding}\n\n# author\n{self._whole(words)}", "questions": {"said": SAID}})
        answers, why = _answers([*guards, *alone], ask) if not self.not_held else ({}, "")
        notes, gone = dict[int, dict[str, Any]](), dict[int, dict[str, Any]]()
        for n, issue, words in named:
            notes[n] = {"quote": words.written or words.text, "at": words.at, "said": None, "guard": None}
            if str(n) not in answers or f"{n} guard" not in answers:
                notes[n]["why"] = f"not answered: {why or self.not_held}"
                continue
            said, guard = answers[str(n)]["p"]["said"]["true"], answers[f"{n} guard"]["p"]["guard"]["true"]
            notes[n] |= {"said": said, "guard": guard}
            if said > BLOCKS and guard < GUARDED:
                why_it_goes = f"{BY_THE_READER}, the author's sentence alone {said:.2f}, guard {guard:.2f}"
                gone[n] = _row_of(issue.to_dict()) | {"function": issue.symbol, "asked": told(issue), "outcome": BLOCKED, "rule": None}
                gone[n] |= {"by": BY_THE_READER, "at": words.at, "why": why_it_goes, "reader": notes[n]}
        return notes, gone, why

    def _whole(self, words: Words) -> str:
        """The author's own piece that the *words* are from, for half of a sentence says less than all of it."""
        quote = _plain(words.text).strip()
        return next((piece.text for piece in self.pieces if quote in _plain(piece.text)), words.written or words.text)

    def _row(self, n: int, issue: Issue, answers: Mapping[str, Any], half: Mapping[str, str]) -> dict[str, Any]:
        """What the rules say of a finding, for the record."""
        row = _row_of(issue.to_dict()) | {
            "function": issue.symbol,
            "asked": told(issue),
            "outcome": NOT_ASKED,
            "rule": None,
            "why": self.not_held,
        }
        if self.why:
            return row | {"outcome": NOT_READ, "why": self.why}
        if not self.rules and not self.not_held:
            return row | {"outcome": NO_RULE, "why": self._why_no_rule()}
        if str(n) in half:
            return row | {"why": half[str(n)], **_parts(answers[str(n)])}
        return row | self._verdict(issue, answers[str(n)]) | {"why": ""} if str(n) in answers else row

    def _by_the_words_alone(self, blocked: Sequence[tuple[int, Issue, dict[str, Any]]], ask: Asks) -> None:
        """Ask of each finding that is to go whether the author's words speak of it, with the whole piece that the rule is from and nothing that its writer has added. It goes only
        where they do."""
        pieces = {n: self.pieces[self.rules[row["rule"] - 1].piece - 1] for n, _, row in blocked}
        answers, why = _answers(
            [
                {"id": str(n), "state": f"# finding\n{told(issue)}\n\n# author\n{pieces[n].text}", "questions": {"said": SAID}}
                for n, issue, _ in blocked
            ],
            ask,
        )
        self.not_held = self.not_held or why
        for n, _, row in blocked:
            row["alone"] = {"piece": pieces[n].n, "said": None}
            if (answer := answers.get(str(n))) is None:
                row |= {"outcome": NOT_ASKED, "why": f"the author's sentence alone was not answered: {why}"}
                continue
            row["alone"]["said"], row["seconds"] = answer["p"]["said"]["true"], _sum(row["seconds"], answer["seconds"])
            if row["alone"]["said"] <= BLOCKS:
                row["outcome"] = NOT_SAID

    def _asked(self, numbered: Sequence[tuple[int, Issue]], ask: Asks) -> tuple[dict[str, Any], dict[str, str]]:
        """The answers for each finding, by its number: the quick question; where the rules that may block hold enough in it, the question in full; and where they do so there, too,
        this once more in the other order, for they have to hold in each, with the guard. And of which findings an answer is missing, and why: nobody blocks by half of a question."""
        order = sorted(numbered, key=lambda one: not any(rule.may_block and rule.place(one[1])["beside"] for rule in self.rules))
        speaks, finding, half = self._speaks(), {n: f"# finding\n{told(issue)}" for n, issue in numbered}, dict[str, str]()
        above, quick, full, back = self._above(), self._quick(), self._in_full(), self._in_full(back=True)

        def held(chances: Mapping[str, Any], questions: Mapping[str, Any]) -> list[str]:
            return [name for name in questions if name in chances and _held(chances[name], speaks) > BLOCKS]

        def other_order(chances: Mapping[str, Any]) -> dict[str, Any]:
            some = {f"{name} back": back[f"{name} back"] for name in held(chances, full)}
            return some | {"guard": GUARD} if some else {}

        def more(what: str, questions: Callable[[Mapping[str, Any]], dict[str, Any]]) -> None:
            rows = [
                {"id": str(n), "state": finding[n], "questions": some}
                for n, _ in order
                if str(n) in answers and str(n) not in half and (some := questions(answers[str(n)]["p"]))
            ]
            came, why = _answers(rows, ask)
            for n in (row["id"] for row in rows):
                if n not in came:
                    half[n] = f"{what} was not answered: {why}"
                    continue
                answers[n]["p"] |= came[n]["p"]
                answers[n]["seconds"] = _sum(answers[n]["seconds"], came[n]["seconds"])
            self.not_held = self.not_held or why

        rows = [{"id": str(n), "state": f"{above}\n\n{finding[n]}", "blocks": [above, finding[n]], "questions": quick} for n, _ in order]
        answers, self.not_held = _answers(rows, ask)
        more("its question in full", lambda chances: full if held(chances, quick) else {})
        more("its second order", other_order)
        return answers, half

    def _speaks(self) -> set[str]:
        """The options that are rules whose words name the harm."""
        return {f"r{rule.n}" for rule in self.rules if rule.may_block}

    def pass_by(self, rows: Sequence[Mapping[str, Any]], why: str) -> None:
        """Findings that nobody holds against the rules, for the record."""
        self.findings += [_row_of(row) | {"outcome": NOT_ASKED, "rule": None, "why": why} for row in rows]

    def _entries(self) -> list[list[tuple[str, str]]]:
        """The rules by their names and words, each with the fault beside it of which the author has not spoken, so many together as one question holds."""
        return [
            [
                entry
                for one in self.rules[at : at + IN_ONE]
                for entry in (
                    (f"r{one.n}", f"{_end(one.done)} Somebody may say: {_end(one.seen[0])} Or: {_end(one.seen[1])}"),
                    (f"f{one.n}", _end(one.border)),
                )
            ]
            for at in range(0, len(self.rules), IN_ONE)
        ]

    def _above(self) -> str:
        """All rules, the text that stands above every finding for the quick question."""
        return "\n".join(["# author", LIST, *(f"{name}: {words}" for some in self._entries() for name, words in some)])

    def _quick(self) -> dict[str, Any]:
        """The question that names the entries of :meth:`_above` by their numbers."""
        return {
            f"quick {n}": {"type": "choice", "instructions": QUICK, "criteria": {name: "" for name, _ in some} | {"none": NONE}}
            for n, some in enumerate(self._entries(), 1)
        }

    def _in_full(self, *, back: bool = False) -> dict[str, Any]:
        """The question with the words of each rule in its options, in the one order or in the other."""
        out = dict[str, Any]()
        for n, some in enumerate(self._entries(), 1):
            options = [*some, ("none", NONE)]
            criteria = dict(options[::-1] if back else options)
            out[f"which {n}{' back' * back}"] = {"type": "choice", "instructions": ASK, "criteria": criteria}
        return out

    def _verdict(self, issue: Issue, answer: Mapping[str, Any]) -> dict[str, Any]:
        chances = answer["p"]
        places = {f"r{rule.n}": rule.place(issue) for rule in self.rules}
        # what decides is the question in full; the quick one says where there was nothing to ask in full
        names = [name for name in chances if name.startswith("which") and not name.endswith(" back")] or [*self._quick()]
        orders = {name: (chances[name], chances.get(f"{name} back")) for name in names}
        speaks = self._speaks()
        beside = {name for name in speaks if places[name]["beside"]}
        can = beside | {f"r{rule.n}" for rule in self.rules if rule.may_block and rule.described}
        outcome, option = verdict([*orders.values()], speaks, can, _guard(answer))
        by = "" if outcome not in (BLOCKED, HELD) else BY_A_COMMENT if option in beside else BY_THE_DESCRIPTION
        # none is an option of each question: the one that it hangs on is that in which none has least
        of = min((name for name in orders if option in orders[name][0]), key=lambda name: _mean(one[option] for one in orders[name] if one))
        asked, both = [one for one in orders[of] if one is not None], _in_both([*orders.values()])
        return {
            "outcome": outcome,
            "rule": int(option[1:]) if option.startswith("r") else None,
            "option": option,
            "by": by,
            "at": places[option]["at"] if by == BY_A_COMMENT else DESCRIPTION if by else "",
            "question": of,
            "together": {
                "can": min(_held(one, can) for one in asked),
                "beside": min(_held(one, beside) for one in asked),
                "said": min(_held(one, speaks) for one in asked),
            },
            "second_order": {
                name: "asked"
                if other is not None
                else f"not asked: the rules that may block have {_held(one, speaks):.2f} together in the {'quick question' if name.startswith('quick') else 'first'}, and need more than {BLOCKS:.2f} in each"
                for name, (one, other) in orders.items()
            },
            "both": both,
            "mean": {name: _mean(pair) for name, pair in both.items()},
            "places": places,
            **_parts(answer),
        }

    def _why_no_rule(self) -> str:
        if not self.pieces:
            return "the author has said nothing"
        became = Counter(self.became(piece).partition(":")[0] for piece in self.pieces)
        return ", ".join(f"{many} of {len(self.pieces)} pieces {what}" for what, many in became.items())

    # -- the record --

    @property
    def is_whole(self) -> bool:
        """Whether the words were read and every finding was held against them: else the same review can come to something else the next time."""
        return not (self.why or self.none_may or self.not_held)

    def sums(self) -> str:
        """The line at the end of the review's notes."""
        may, many = sum(rule.may_block for rule in self.rules), Counter(row["outcome"] for row in self.findings)
        by = Counter(row["by"] for row in self.findings if row["outcome"] == BLOCKED)
        ways = f" ({', '.join(f'{by[way]} {way}' for way in (BY_THE_READER, BY_A_COMMENT, BY_THE_DESCRIPTION) if by[way])})"
        said = [f"{outcome} {many[outcome]}{ways if outcome == BLOCKED else ''}" for outcome in OUTCOMES if many[outcome]]
        why = [
            f"{what}: {one}"
            for what, one in (
                ("The words were not read", self.why),
                ("No rule may block", self.none_may),
                ("Not every finding was held against them", self.not_held),
            )
            if one
        ]
        found = f"{len(self.findings)} finding{'s' * (len(self.findings) != 1)}{': ' if said else ''}{', '.join(said)}"
        return ". ".join(
            [f"The author's words as rules: {len(self.pieces)} pieces, {len(self.rules)} rules, {may} of them may block; {found}", *why]
        )

    def to_dict(self) -> dict[str, Any]:
        """For the record of a run, so that nobody has to ask anything again to see where a finding got through."""
        return {
            "why": self.why,
            "none_may": self.none_may,
            "not_held": self.not_held,
            "limits": {"together": BLOCKS, "alone": BLOCKS, "guard": GUARDED, "lines": BESIDE},
            "seconds": {name: round(took, 1) for name, took in self.seconds.items()},
            "uses": [asdict(use) for use in self.uses],
            "sums": self.sums(),
            "pieces": [
                {"n": one.n, "source": one.source, "at": one.at, "text": one.text, "became": self.became(one)} for one in self.pieces
            ],
            "rules": [asdict(rule) | {"may_block": rule.may_block} for rule in self.rules],
            "refused": self.refused,
            "findings": [{"n": n, **row} for n, row in enumerate(self.findings, 1)],
        }


def _piece_of(said: object, pieces: Sequence[Piece]) -> tuple[Piece | None, str]:
    """The piece in which the quote of a row of the writer's answer stands, or why the row is no rule. A wrong number is put right where the words stand in one piece alone."""
    if not isinstance(said, dict) or said.keys() != PARTS or said["kind"] not in KINDS or not isinstance(said["names_harm"], bool):
        return None, "a part is missing or another one"
    seen = said["seen"] if isinstance(said["seen"], list) and len(said["seen"]) == 2 else [None]
    if not all(isinstance(one, str) and one.strip() for one in (*seen, said["done"], said["border"], said["quote"])):
        return None, "a part is missing or another one"
    n, quote = said["from"], _flat(said["quote"])
    if len(_plain(quote).strip()) < QUOTE_MIN:
        return None, "its quote is too short to tell"
    there = [piece for piece in pieces if quote in piece.text]
    if named := next((piece for piece in there if type(n) is int and piece.n == n), None):
        return named, ""
    if len(there) == 1:
        return there[0], ""
    return None, f"its quote does not stand in piece {n}" + (f", but in {', '.join(str(piece.n) for piece in there)}" if there else "")


#: The two orders of one question: the chance of each option in the one and in the other, None where that was not asked.
Orders = Sequence[tuple[Mapping[str, float], Mapping[str, float] | None]]


def _mean(both: Iterable[float | None]) -> float:
    """Of the orders that were asked."""
    asked = [one for one in both if one is not None]
    return sum(asked) / len(asked)


def _held(one: Mapping[str, float], names: Collection[str]) -> float:
    """What the options *names* have together in one order of a question."""
    return sum(chance for name, chance in one.items() if name in names)


def _in_both(orders: Orders) -> dict[str, tuple[float, float | None]]:
    """The chance of each option in the one order and in the other; of none, which each question has, that of the question where it is least."""
    out = dict[str, tuple[float, float | None]]()
    for one, other in orders:
        for name in one:
            mine = one[name], other[name] if other is not None else None
            out[name] = min(out.get(name, mine), mine, key=_mean)
    return out


def together(orders: Orders, names: Collection[str]) -> tuple[float, int]:
    """What the options *names* have together in each of the two orders, in the question where that is most, and which question that is. One that was asked in one order alone
    holds nothing."""
    shares = [min(_held(one, names), _held(other, names)) if other is not None else 0.0 for one, other in orders]
    return max(shares), shares.index(max(shares))


def verdict(orders: Orders, speaks: Collection[str], can: Collection[str], guard: float) -> tuple[str, str]:
    """What becomes of a finding, and the option that this hangs on. *speaks*: the rules whose words name the harm; *can*: those of them whose words stand where they block.
    A rule that names the deed alone and a fault of which the author has not spoken let it pass."""
    share = {name: _mean(both) for name, both in _in_both(orders).items()}

    def first(names: Collection[str], of: int) -> str:
        return max((name for name in orders[of][0] if name in names), key=share.__getitem__)

    held, of = together(orders, can)
    if held > BLOCKS:
        return BLOCKED if guard < GUARDED else HELD, first(can, of)
    held, of = together(orders, speaks)
    if held > BLOCKS:
        return SHOWN, first(speaks, of)
    if (option := max(share, key=share.__getitem__)) in speaks:
        return UNDER, option
    return MAY_NOT if option.startswith("r") else CHOSE, option


def told(issue: Issue) -> str:
    """A finding as the review tells it: what goes wrong, how that comes about, and what another row says of the same."""
    return "\n".join(filter(None, [issue.what, issue.how, *issue.also])).strip()


def is_whole(chances: object, questions: Mapping[str, Any]) -> bool:
    """Whether each of the *questions* has a chance for each of its options, and for nothing else."""

    def one(name: str, asked: Mapping[str, Any]) -> bool:
        said = chances.get(name) if isinstance(chances, dict) else None
        if not isinstance(said, dict) or said.keys() != asked["criteria"].keys():
            return False
        sound = all(isinstance(n, int | float) and not isinstance(n, bool) and math.isfinite(n) and 0 <= n <= 1 for n in said.values())
        return sound and abs(sum(said.values()) - 1) <= _WHOLE

    return isinstance(chances, dict) and chances.keys() == questions.keys() and all(one(*asked) for asked in questions.items())


def _answers(rows: list[dict[str, Any]], ask: Asks) -> tuple[dict[str, Any], str]:
    """Those answers of the decider that are whole, by the id of their row, and why there is not one for each."""
    answers, why = ask(rows) if rows else ({}, "")
    out = {row["id"]: one for row in rows if (one := answers.get(row["id"])) is not None and is_whole(one["p"], row["questions"])}
    return out, (why or "the decider gave no answer, or not all of one") if len(out) < len(rows) else ""


def _parts(answer: Mapping[str, Any]) -> dict[str, Any]:
    """What the decider said of a finding, for the record."""
    chances = {name: one for name, one in answer["p"].items() if name != "guard"}
    return {"guard": _guard(answer) if "guard" in answer["p"] else None, "chances": chances, "seconds": answer["seconds"]}


def _guard(answer: Mapping[str, Any]) -> float:
    """The chance that a finding tells of a harm for which nothing is taken out. It is asked only where a rule could take it out: without an answer nothing goes."""
    return answer["p"].get("guard", {"true": 1.0})["true"]


def _sum(one: float | None, other: float | None) -> float | None:
    return None if one is None and other is None else (one or 0) + (other or 0)


def _row_of(said: Mapping[str, Any]) -> dict[str, Any]:
    return {name: said.get(name) for name in ("path", "line", "severity", "what")}


def _end(text: str) -> str:
    return _flat(text).rstrip(".") + "."


# -- the decider ----------------------------------------------------------------------------------------------------------


def decide(
    command: Sequence[str],
    rows: Sequence[Mapping[str, Any]],
    *,
    scratch: Path,
    seconds: float,
    keep: Callable[[str, str], None],
) -> tuple[dict[str, Any], str]:
    """The answers of the decider by the id of each row, and why there are not all. What it wrote until its time was over counts; of one that ended with an error nothing does, for
    nobody knows from where on it was wrong. It gets *seconds*, and ends with the review, in either case with all that it has started: the review's own helpers are ended by then, so it
    has a group of its own. *scratch*: where it starts and its own files go, which the review removes: in the folder of the project a file of that could stand in for one of the program.
    *keep*: writes down what went in and what came."""
    given = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    keep("asked.jsonl", given)
    if seconds <= 0:
        return {}, "the decider had no time left"
    why, came, errors, failed = "", b"", b"", False
    try:
        env = os.environ | {"TMPDIR": str(scratch)}
        with Children() as own:  # the runner of git takes any command
            done = own.call(partial(run_git, command, cwd=scratch, env=env, input=given.encode(), timeout=seconds))
        came, errors = done.stdout, done.stderr
        failed = done.returncode != 0
        why = f"the decider ended with {done.returncode}" if failed else ""
    except subprocess.TimeoutExpired as exc:
        came, errors = exc.output or b"", exc.stderr or b""
        why = f"the decider was not through after {seconds:.0f} seconds"
    except OSError as exc:
        why = f"the decider could not be started: {exc.strerror or type(exc).__name__}"
    keep("answered.jsonl", came.decode(errors="replace"))
    keep("errors.txt", errors.decode(errors="replace"))
    return {} if failed else _read(came), why


def _read(came: bytes) -> dict[str, Any]:
    out = dict[str, Any]()
    for line in as_lines(came.decode(errors="replace")):
        try:
            said = json.loads(line)
        except ValueError:
            continue
        if isinstance(said, dict) and isinstance(said.get("id"), str) and "p" in said:
            took = said.get("seconds")
            out[said["id"]] = {"p": said["p"], "seconds": took if isinstance(took, int | float) else None}
    return out


# -- who reads the record ---------------------------------------------------------------------------------------------------


def step(record: Mapping[str, Any], row: Mapping[str, Any], sentence: str) -> str:
    """Where a finding got through of which somebody knows the *sentence* of the author that names it."""
    if record["why"]:
        return f"{NOT_READ}: {record['why']}"
    said = _flat(sentence)
    at = [one for one in record["pieces"] if said in one["text"] or (len(one["text"]) > 20 and one["text"] in said)]
    own = {f"r{rule['n']}": rule for rule in record["rules"] if rule["piece"] in {one["n"] for one in at}}
    if row["outcome"] in (BLOCKED, SHOWN, NOT_SAID):
        return f"{_way(record, row)}, {'its' if row['option'] in own else 'another'} rule" if "option" in row else _way(record, row)
    if not at:
        return f"{NOT_READ}: the sentence stands in none of the {len(record['pieces'])} pieces"
    if not own:
        return f"{NO_RULE}, because: " + "; ".join(f"piece {one['n']} ({one['at']}) {one['became']}" for one in at)
    if not any(rule["may_block"] for rule in own.values()):
        return f"{MAY_NOT}: " + "; ".join(f"rule {rule['n']}, {_readers(rule)}" for rule in own.values())
    if "option" in row and row["outcome"] != HELD and row["option"] not in own:
        return f"{CHOSE}: {_option(row, row['option'])}; {', '.join(_option(row, name) for name in own)}"
    return _way(record, row)


def _way(record: Mapping[str, Any], row: Mapping[str, Any]) -> str:
    """The outcome of a finding with the numbers that decided it."""
    if "option" not in row or row["outcome"] == NOT_ASKED:
        return f"{row['outcome']}: {row['why']}"
    limits, held, option = record["limits"], row["together"], _option(row, row["option"])
    alone = "" if row["second_order"][row["question"]] == "asked" else f" {_alone(row)}"
    alone_said, guard = ("" if one is None else f"{one:.2f}" for one in (row.get("alone", {}).get("said"), row["guard"]))
    how = {
        BLOCKED: f"{BLOCKED} by rule {row['rule']} {row['by']}, {held['can']:.2f} together, guard {guard}, the author's sentence alone {alone_said}",
        HELD: f"{HELD}, {guard} (limit {limits['guard']:.2f}): rule {row['rule']} {row['by']}, {held['can']:.2f} together",
        NOT_SAID: f"the author's sentence alone: {alone_said}, so it stays: rule {row['rule']} {row['by']}, {held['can']:.2f} together",
        SHOWN: f"{SHOWN}: rule {row['rule']}, {held['said']:.2f} together, {held['can']:.2f} of it where it can block",
        MAY_NOT: f"{MAY_NOT}: {option}" + (f", {_readers(record['rules'][row['rule'] - 1])}" if row["rule"] else ""),
        CHOSE: f"{CHOSE}: {option}",
        UNDER: f"{UNDER} (limit {limits['together']:.2f}): rule {row['rule']}, {held['said']:.2f} together{alone}",
    }
    return how[row["outcome"]]


def _option(row: Mapping[str, Any], name: str) -> str:
    said = "none" if name == "none" else f"{'rule' if name[0] == 'r' else 'the unsaid fault of rule'} {name[1:]}"
    return f"{said} {_orders(row, name)}"


def _orders(row: Mapping[str, Any], name: str) -> str:
    """The chance of an option in the one order and in the other."""
    one, other = row["both"][name]
    return f"{one:.2f}/{other:.2f}" if other is not None else f"{one:.2f} {_alone(row)}"


def _alone(row: Mapping[str, Any]) -> str:
    return _QUICK_ALONE if row["question"].startswith("quick") else _FIRST_ALONE


def _near(record: Mapping[str, Any], row: Mapping[str, Any]) -> str:
    """The rules that the small model saw in a finding, or the nearest one, each with the author's words and where these stand."""
    if "option" not in row:
        return ""
    chances = {rule["n"]: row["mean"][f"r{rule['n']}"] for rule in record["rules"]}
    order = sorted(chances, key=lambda n: -chances[n])
    out = list[str]()
    for n in [n for n in order if chances[n] > _SEEN] or order[:1]:
        name = f"r{n}"
        rule, place, both = record["rules"][n - 1], row["places"][name], _orders(row, name)
        away = "" if place["lines_away"] is None else f", {place['lines_away']} lines away"
        same = "" if not rule["comments"] else ", the same function" if place["same_function"] else ", not the same function"
        out.append(f'rule {n} {both} "{rule["quote"]}" ({place["at"]}{same}{away})')
    return "; ".join(out)


def _readers(rule: Mapping[str, Any]) -> str:
    return f"the two readers say {' and '.join(one or 'nothing' for one in rule['readers'])}"


def shown(record: Mapping[str, Any], says: Mapping[int, str] | None = None) -> list[str]:
    """One line for each finding of a *record*: where it got through, or by which rule it was blocked. *says*: by the number of a finding the sentence of the author that names it."""
    out = [record["sums"]]
    for row in record["findings"]:
        sentence = (says or {}).get(row["n"])
        way = step(record, row, sentence) if sentence is not None else _way(record, row)
        near = f" | {said}" if (said := _near(record, row)) else ""
        of = f"(statement {one['statement']} of {one['of']} in one finding) " if (one := row.get("merged")) else ""
        out.append(f"{row['n']}. {row['path']}:{row['line']} {of}{way}{near} | {_flat(row['what'])}")
    return out


def main(argv: Sequence[str] | None = None) -> None:
    ap = argparse.ArgumentParser(
        prog="python -P -m code_intel.review.author_rules", description="Where each finding got through the author's rules."
    )
    ap.add_argument("record", type=Path, help="author-rules.json of a review with --decider and --out")
    ap.add_argument(
        "--says",
        nargs=2,
        action="append",
        default=[],
        metavar=("N", "SENTENCE"),
        help="the author's sentence that names finding N (repeatable)",
    )
    args = ap.parse_args(argv)
    print("\n".join(shown(json.loads(args.record.read_text()), {int(n): sentence for n, sentence in args.says})))


if __name__ == "__main__":
    main()
