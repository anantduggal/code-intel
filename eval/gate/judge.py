"""Holds what a new version of code-intel does with a real project beside what the present one does::

    python eval/gate/judge.py BASE.json.gz NEW.json.gz [--named FILE ...] [--slow OUT.json] [--again BASE.json.gz NEW.json.gz]

Both files are of :mod:`side`. It ends with 1 where something that worked is gone, less sure, slower or ends in an error, and where the new version says
for certain what the present one does not: a link, a caller that will break. It ends with 3 where seconds or memory are among what speaks against the
new version, which a second run of both on one machine settles (*--again*), and with 0 where nothing does. The second run is of the steps in *--slow*
alone, by project.

A change that means it names it: a line ``project | what | where | why | how many`` in a FILE, as ``tokio | link | CALLS * => src/lib.rs:Bus.* | * | 12`` or
``nebula | answer | impact * | no more under 'lines_without_a_link* | 5067``. The number has to be right, and some of what a line covers is printed, for
whoever reads the change. A command that did not end, and a side without its answers, are never named away."""

from __future__ import annotations

import argparse
import gzip
import json
import random
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator
from fnmatch import fnmatchcase
from pathlib import Path
from statistics import median
from typing import Any, NamedTuple

#: What two runs of one version differ by at most, and what nobody notices
SLOWER, SECONDS = 1.3, 2.0
#: One question takes that much longer by chance alone, where Python clears its memory: told, and no more. All forms of a question about one symbol do not
LONGER = 1.5, 0.3
#: From here on two questions about one symbol speak against the new version, or one that takes SECONDS more; and the middle of all that take SOME seconds,
#: where there are as many as MANY
A_QUESTION, THE_MIDDLE, SOME, MANY = 3.0, 1.15, 0.3, 10
LARGER, MIB = 1.25, 100
#: From here on a link is shown as certain (code_intel.graph.CONFIDENT)
CERTAIN = 0.8
#: An answer that names more than so many times as many symbols, and so many more: it can be right, and somebody has to have read it
WIDER, SYMBOLS = 2, 20
#: As much of a line as is kept
A_TEXT = 140
TIERS = ("will_break", "may_not_fit", "uses_it", "likely_affected", "may_need_testing")
SAID_TO_BREAK = TIERS[:2]
#: The update that only the new side makes, see :mod:`side`
OVER = "over the graph of the present version"
NONE = "the present version makes no graph"
#: The update over one ordinary commit, and the review of it
ONE = "one commit"
#: The command that prints what a review hands to a model: each finding with the lines that show it, as many as there is room for
HANDED = "review-context"
#: What stands there is told to be wrong
SAYS_IT_FAILS = ("findings", "removed", "dead_code", "removed, referenced_by", "confirmed", "unreachable")
NOT_RUN = "it did not run on the new side"
#: How a ``pr`` ended that says in its answer that its checks failed: it has no findings, and the rest of it stands
NO_CHECKS = "no checks"
#: What stands in the place of an answer
NO_ANSWER = ("crash", "none")
THE_SAME = "answers that are the same"
#: Who made a step of the new side, where it was not the new version
PRESENT = "the present version"
#: What both versions are asked about the symbols whose links differ between their graphs, see :mod:`side`: the steps of the one and of the other
MOVED = "where the links moved"
MOVED_BUILD, MOVED_BEFORE, MOVED_NOW = f"{MOVED}: {PRESENT}", f"{MOVED}: {PRESENT} is asked", f"{MOVED}: asked"
#: The steps that the new side alone has, each with those in which the present version did the like and may have complained of the same
ALIKE = {f"{OVER}: update": ("build", f"{OVER}: before"), f"{OVER}: read": ("read",), MOVED_NOW: (MOVED_BEFORE,)}
#: The step of :mod:`ask`, a program of the gate itself
QUESTIONS = "impact and callers"
#: What was not compared, as neither version could do it: a fault of the present one, or a thing that the gate does not test
NEITHER = "commands that fail on both sides, and so say nothing", "questions that crash on both sides, and so say nothing"
#: The answer says it in another place
STILL = ", under another heading still"
#: The lines of an answer that name what was asked for and lead nowhere, by their name
LEFT = "lines_without_a_link"
#: Of those, what has to agree with the rows beside it
COUNTED = ("counts", "count", "summary", "symbol", "test_commands")
#: What an answer for an agent names: a line of a file, and a name in the text
IN_TEXT = re.compile(r"[\w./\[\]@-][\w./\[\]()@-]*\.[a-z]{1,5}:\d+|`[^`\\]{1,120}`(?::\d+)?")
#: Fields of a finding and of a row that somebody acts on: another value is told, as what is gone is
OF_A_FINDING = ("severity", "title", "message", "line", "path", "evidence", "suggestion")
#: Of an answer: how it was reached, and sums of what stands in it anyway
ASIDE = (
    "counts",
    "count",
    "cpu",
    "elapsed_ms",
    "spec",
    "symbol",
    "test_commands",
    "files",
    "depth",
    "footer",
    "top_files",
    "stats",
    "issues",
    "units",
    "base",
    "head",
    "summary",
    "timings",
    "budget",
    "omitted",
)


class Fault(NamedTuple):
    what: str
    where: str
    said: str
    #: Of an answer: what it is about, a line or a symbol. The same line is gone from the answer for each name that leads to it, and it is told once
    thing: str = ""

    @property
    def is_measured(self) -> bool:
        return self.what in ("seconds", "memory")


class Notes:
    """What speaks against nothing and is for whoever reads the change: how many of each, and some of them, drawn."""

    def __init__(self) -> None:
        self.many: Counter[str] = Counter()
        self.seen: dict[str, list[str]] = defaultdict(list)
        self.slowest: dict[str, list[str]] = {}
        self.more: dict[str, set[str]] = defaultdict(set)

    def lines(self) -> Iterator[str]:
        if asked := self.many["answers"]:
            other = asked - self.many[THE_SAME]
            yield f"answers compared: {asked}, " + (f"{other} of them say something else" if other else "all the same")
        for word, many in sorted(self.many.items()):
            if many and word not in ("answers", THE_SAME):
                yield f"{word}: {many}"
        for word, found in sorted((word, found) for word, found in self.seen.items() if found):
            yield f"{word}: {len(found)}, some of them"
            for each in _drawn(found):
                yield f"   {each}"
        for word, things in sorted(self.more.items()):  # what a repair brings back
            yield f"said that was not, {word}: {len(things)}, some of them"
            for each in _drawn(sorted(things), 5):
                yield f"   {each}"
        for word, found in sorted(self.slowest.items()):
            yield f"{word}: {len(found)}, the slowest of them"
            for each in found[:10]:
                yield f"   {each}"


def endings(base: dict[str, Any], new: dict[str, Any], notes: Notes) -> Iterator[Fault]:
    """How the commands ended, before anything that they said: a side that crashed has no users, and that is no answer. What failed and ends well now is
    good news, and what the new side alone could be asked has to end well by itself."""
    for name in {**base["ran"], **new["ran"]}:
        was, now = base["ran"].get(name), new["ran"].get(name)
        if now is None:
            yield Fault("ended", name, NOT_RUN)
        elif now["end"] == "ok":
            notes.many["commands that failed and end well now"] += was is not None and was["end"] != "ok"
        elif was is None or was["end"] == "ok":
            yield Fault("ended", name, f"{now['end']} after {now['wall']} s: {now.get('why', '')[-400:]}")
        elif name == QUESTIONS:
            yield Fault("ended", name, f"on both sides, so not one question is compared: {_error(now)}")
        elif _error(was) != _error(now):
            yield Fault("ended", name, f"it fails on both sides, and with another error now: {_error(was)} -> {_error(now)}")
        else:
            notes.seen[NEITHER[0]].append(f"{name} | {_error(now)}")
    if not new.get("graph"):
        yield Fault("ended", "build", "the new side has no graph")


def _error(ran: dict[str, Any]) -> str:
    """The last line of what a command said, without what differs from run to run: places and numbers."""
    said = [line.strip() for line in ran.get("why", "").splitlines() if line.strip()]
    return f"{ran['end']}: {re.sub(r'/[^ ]+|[0-9]+', '..', said[-1])[:200]}" if said else ran["end"]


def costs(base: dict[str, Any], new: dict[str, Any], notes: Notes) -> Iterator[Fault]:
    for name, was in base["ran"].items():
        now = new["ran"].get(name, {})
        if was["end"] != "ok" or now.get("end") != "ok":
            continue
        if now["cpu"] > was["cpu"] * SLOWER + SECONDS:
            yield Fault("seconds", name, f"{was['cpu']} -> {now['cpu']} s of the processor")
        if now["mib"] > was["mib"] * LARGER + MIB:
            yield Fault("memory", name, f"{was['mib']} -> {now['mib']} MiB")
    yield from _questions(base, new, notes)


def _questions(base: dict[str, Any], new: dict[str, Any], notes: Notes) -> Iterator[Fault]:
    """All questions together hid one that took twenty times as long, and one alone is half a second slower by chance, in both of two runs."""
    was_asked, is_asked = ((side["answers"].get("the whole project") or {}) for side in (base, new))
    symbols = (new.get("graph") or {"nodes": {}})["nodes"]
    slower, seconds = LONGER
    longer, slow, times = [], defaultdict(list), []
    for name in sorted(was_asked.keys() & is_asked.keys()):
        before, after = was_asked[name].get("cpu"), is_asked[name].get("cpu")
        if before is None or after is None:
            notes.many["questions without a clock"] += 1
            continue
        if before >= SOME:
            times.append(after / before)
        if after <= before * slower + seconds:
            continue
        rows, rows_now = (_things(side[name]) for side in (was_asked, is_asked))
        growth = rows_now / rows if rows else float("inf") if rows_now else 1.0
        said = f"{before} -> {after} s of the processor for one question, {rows} -> {rows_now} things in its answer"
        longer.append((after, f"{name} | {said}"))
        if after > before * A_QUESTION * max(growth, 1.0):  # it may take its time for what it did not find before
            who = re.sub(r"^(mcp )?[\w-]+ ", "", name)
            about = name_of(who) if who in symbols else re.split(r"[:./]", who)[-1].partition("#")[0]
            slow[about].append((after - before, Fault("a slow question", name, said)))
    for found in slow.values():
        yield from (fault for more, fault in found if len(found) > 1 or more > SECONDS)
    if longer:
        notes.slowest["questions that take longer"] = [said for _, said in sorted(longer, reverse=True)]
    if len(times) >= MANY and (middle := median(times)) > THE_MIDDLE:
        yield Fault("seconds", "the middle of all questions", f"{middle:.2f} times as long, of {len(times)} questions")


def _things(answer: dict[str, Any]) -> int:
    """How many symbols and lines an answer names, each once: the same one under a second heading is no more of an answer."""
    return 0 if not answer.keys().isdisjoint(NO_ANSWER) else len({what for _, what in Told(answer).named})


def complaints(base: dict[str, Any], new: dict[str, Any]) -> Iterator[Fault]:
    """What a command that ended well said of an error on the way."""
    present = base["ran"] | {name: now for name, now in new["ran"].items() if now.get("by") == PRESENT}
    for name, now in new["ran"].items():
        if now.get("by") == PRESENT:
            continue
        known = {each for step in (name, *ALIKE.get(name, ())) for each in present.get(step, {}).get("complaints", ())}
        for each in now.get("complaints", ()):
            if each not in known and now["end"] == "ok":
                yield Fault("complaint", name, each)


def _file(symbol: str) -> str:
    return symbol.split(":", 1)[0]


def _shown(link: str) -> str:
    kind, user, target = link.split("\t")
    return f"{kind} {user} => {target}"


def _drawn(found: list[Any], many: int = 10) -> list[Any]:
    return random.Random(0).sample(found, min(many, len(found)))


def name_of(symbol: str) -> str:
    """``price`` of ``shop.py:Cart.price:Method``, and of the second function in it that has no name."""
    return symbol.rpartition(":")[0].rpartition(":")[2].rpartition(".")[2].partition("#")[0]


def _stands_in(name: str, text: str) -> bool:
    return len(text) >= A_TEXT or re.search(rf"(?<![\w$]){re.escape(name)}(?![\w$])", text) is not None


def _sure(graph: dict[str, Any], link: str, line: int) -> float:
    """How sure a link is in one of its lines: it has the certainty of its surest one, and a line that is less sure says so itself."""
    return graph.get("less_sure", {}).get(link, {}).get(str(line), graph["links"][link][0])


def _leads(graph: dict[str, Any]) -> dict[str | tuple[str, int], dict[str, float]]:
    """Where each symbol and each line of a file leads to, and how surely."""
    leads: dict[str | tuple[str, int], dict[str, float]] = defaultdict(dict)
    for link, (sure, lines, _) in graph["links"].items():
        _, user, target = link.split("\t")
        for start, how in ((user, sure), *(((_file(user), line), _sure(graph, link, line)) for line in lines)):
            leads[start][target] = max(leads[start].get(target, 0.0), how)
    return leads


def _new_ones(
    ahead: dict[str, float], leads: dict[str | tuple[str, int], dict[str, float]], is_new: set[str], sure: float
) -> Iterator[tuple[str, str]]:
    """The new symbols among those *ahead* and what is behind them, as far as one new symbol leads to the next: the first of the way, and each."""
    seen, left = set[str](), [(symbol, symbol) for symbol, how in ahead.items() if symbol in is_new and how >= sure]
    while left:
        first, symbol = left.pop()
        if symbol not in seen:
            seen.add(symbol)
            yield first, symbol
            left += [(first, further) for further, how in leads.get(symbol, {}).items() if further in is_new and how >= sure]


def links(base: dict[str, Any], new: dict[str, Any], notes: Notes) -> Iterator[Fault]:
    """Each link that is gone or less sure, as a whole or in one of its lines. One is not gone where the same line leads to the same symbol still, from another user or by another kind of
    link: a function in a function that is a symbol now takes over the calls in it. Nor where the line leads there through symbols that are new:
    ``api.get(..)`` was a use of all that ``const api = create(root())`` uses, and now it is one of ``api``. A line that names the symbol itself has to
    lead to it: ``api.get(root())``."""
    was, now = base["graph"]["links"], new["graph"]["links"]
    is_new = new["graph"]["nodes"].keys() - base["graph"]["nodes"].keys()
    texts = base.get("texts", {}) | new.get("texts", {})
    leads = _leads(new["graph"])

    def through(start: str | tuple[str, int], target: str, sure: float) -> str | None:
        """The new symbol by which *start* leads to *target* still, "" where it does so by itself, None where it does not."""
        if isinstance(start, tuple) and leads[start].get(target, 0.0) >= sure:
            return ""
        if isinstance(start, tuple) and _stands_in(name_of(target), texts.get(f"{start[0]}:{start[1]}", "")):
            return None
        ways = _new_ones(leads[start], leads, is_new, sure)
        return next((first for first, symbol in ways if leads[symbol].get(target, 0.0) >= sure), None)

    before: dict[tuple[str, int, str], float] = defaultdict(float)
    for link, (_, lines, _) in was.items():
        _, user, target = link.split("\t")
        for line in lines:
            before[_file(user), line, target] = max(before[_file(user), line, target], _sure(base["graph"], link, line))
    for link, (sure, lines, _) in now.items():
        if sure < CERTAIN:
            if link not in was:
                notes.seen["uncertain links that are new"].append(f"{_shown(link)} | {sure}, lines {lines[:8]}")
            continue
        _, user, target = link.split("\t")
        surely = [line for line in lines if _sure(new["graph"], link, line) >= CERTAIN > before.get((_file(user), line, target), 0.0)]
        if link in was and was[link][0] < CERTAIN:
            yield Fault("surer", _shown(link), f"{was[link][0]} -> {sure}, lines {(surely or lines)[:8]}")
        elif link not in was and (surely or not lines):
            yield Fault("new link", _shown(link), f"{sure}, lines {surely[:8]}")
        elif surely:
            yield Fault("new line of a link", _shown(link), f"{sure}, lines {surely[:8]}")
    for link, (sure, lines, _) in was.items():
        if link in now:
            if now[link][2] != base["graph"]["links"][link][2]:
                notes.seen["links that say something else besides"].append(_shown(link))
            if now[link][0] < sure:
                yield Fault("less sure", _shown(link), f"{sure} -> {now[link][0]}")
            _, user, target = link.split("\t")
            for line in lines:
                place, had = (_file(user), line), _sure(base["graph"], link, line)
                if line in now[link][1]:
                    if now[link][0] >= sure and leads[place][target] < had:
                        yield Fault("less sure", _shown(link), f"line {line}: {had} -> {leads[place][target]}")
                elif through(place, target, had) is None:
                    yield Fault("line of a link", _shown(link), f"line {line}")
                else:
                    notes.many["lines that lead there by another user or a new symbol"] += 1
            continue
        _, user, target = link.split("\t")
        starts = [((_file(user), line), _sure(base["graph"], link, line)) for line in lines] or [(user, sure)]
        by = [through(start, target, how) for start, how in starts]
        if None in by:
            yield Fault("link", _shown(link), f"{sure}, lines {lines[:8]}")
        elif not any(by):
            notes.many["links with another user in the same line"] += 1
        else:
            notes.seen["links that go through a new symbol"].append(f"{_shown(link)} | through {', '.join(sorted({*filter(None, by)}))}")


def symbols(base: dict[str, Any], new: dict[str, Any], notes: Notes) -> Iterator[Fault]:
    was, now = base["graph"]["nodes"], new["graph"]["nodes"]
    for symbol, (*said, dead) in was.items():
        if symbol not in now:
            yield Fault("symbol", symbol, "it is in the graph no more")
            continue
        *said_now, dead_now = now[symbol]
        if _is_acted_on("", "dead_status", str(dead or "alive"), str(dead_now or "alive"), None):
            yield Fault("said otherwise", symbol, f"it was {dead or 'alive'}, and is {dead_now}")
        for word, a, b in zip(("kind", "first line", "last line", "note"), said, said_now, strict=True):
            if a != b:
                notes.seen[f"{word} of a symbol that is another"].append(f"{symbol} | {a} -> {b}")
    notes.seen["a note names no symbol, on both sides"] += sorted(set(new["graph"]["nowhere"]) & set(base["graph"]["nowhere"]))
    for note in sorted(set(new["graph"]["nowhere"]) - set(base["graph"]["nowhere"])):
        yield Fault("a note names no symbol", note.replace("\t", " "), "")


def updates(base: dict[str, Any], new: dict[str, Any], notes: Notes) -> Iterator[Fault]:
    for name in {**base["updates"], **new["updates"]}:
        was, now = base["updates"].get(name, {}), new["updates"].get(name)
        if name == OVER and now is not None and now["mode"] == NONE:
            notes.many["left out, as the present version makes no graph: its update"] += 1
            continue
        if name == ONE and now is not None and now["mode"] == "full":  # one commit can change what a whole build is needed for
            if was.get("mode") == "incremental":
                yield Fault("update", name, "it was no update but a build: full")
            continue
        if now is None or "gone" not in now:
            yield Fault("ended", f"update, {name}", "nothing to compare")
            continue
        if now["mode"] != "incremental" and name != OVER:  # another version may have to begin anew
            yield Fault("update", name, f"it was no update but a build: {now['mode']}")
        for word in ("gone", "new", "says something else", "symbols"):
            known = set(was.get(word, ()))
            notes.many[f"updates of the present side, {word}"] += len(known)
            for each in now[word]:
                if each not in known:
                    yield Fault("update", f"{name}, {word}", each.replace("\t", " "))


class Told:
    """What an answer says: the ``tiers`` of the symbols, each thing that it ``named`` with its heading, a symbol and a line of a file, the ``fields`` of each
    row, and the ``counts`` that stand beside the rows."""

    def __init__(self, answer: dict[str, Any]) -> None:
        self.tiers: dict[str, str] = {}
        self.named: set[tuple[str, str]] = set()
        self.fields: dict[tuple[str, str, str], str] = {}
        self.many: Counter[tuple[str, str]] = Counter()
        self.counts: dict[str, int] = {}
        for word, found in answer.items():
            if word == "tiers":
                for tier, rows in found.items():
                    for row in rows:
                        self.tiers[row["id"]] = tier
                        self.read("tiers", row)
                    self.counts[f"rows of {tier}"] = len(rows)
            elif word not in ASIDE:
                self.read(word, found)
            elif word in COUNTED:
                self.count(word, found)
            if isinstance(found, list):
                self.counts[f"rows of {word}"] = len(found)

    def count(self, word: str, found: Any) -> None:
        if isinstance(found, bool | int):
            self.counts[word] = int(found)
        elif isinstance(found, dict):
            for each, said in found.items():
                self.count(f"{word}, {each}", said)
        elif isinstance(found, list):
            self.named.update((word, str(each)) for each in found)
        elif isinstance(found, str) and "dead" in word:
            self.fields["symbol", "it", "dead_status"] = found

    def places(self, heading: str, found: Any, file: str) -> None:
        for each in found:
            line = each[0] if isinstance(each, list) and each else each
            if isinstance(line, int):
                self.named.add((heading, f"{file}:{line}"))

    def read(self, heading: str, found: Any) -> None:
        if isinstance(found, list) and len(found) > 1 and isinstance(found[0], str) and isinstance(found[1], int):
            self.named.add((heading, f"{found[0]}:{found[1]}"))  # a line without a row of its own: its file, and where
        elif isinstance(found, list):
            for each in found:
                self.read(heading, each)
        elif isinstance(found, dict):
            file = found.get("file_path") or found.get("path") or found.get("file")
            if file is None:
                for word, each in found.items():
                    under = f"{heading}, {word}" if heading else word
                    if word not in ASIDE:
                        self.read(under, each)
                    elif word in COUNTED:
                        self.count(under, each)
                return
            self.row(heading, found, file)
        elif heading == "text":
            for each in IN_TEXT.findall(found):  # ``[id].ts:5`` is a file, and ``[shop.ts:5`` begins a list of them
                self.named.add((heading, each if each.count("[") == each.count("]") else each.lstrip("[")))
        elif isinstance(found, str) and heading:
            self.named.add((heading, found))
        elif isinstance(found, bool | int):
            self.counts[heading] = int(found)

    def row(self, heading: str, row: dict[str, Any], file: str) -> None:
        line = row.get("line")
        by_line = f"{file}:{line}" if isinstance(line, int) else file
        who = str(row.get("id") or row.get("name") or by_line)
        if "rule" in row:
            # A review has one finding of a rule for a symbol. Several without one can stand on one line, and each says what it is about.
            about = row.get("symbol") or f"at {by_line}: {row.get('title')}"
            who = f"{row['rule']} {about}"
        self.many[heading, who] += 1
        if (nth := self.many[heading, who]) > 1:
            who = f"{who} ({nth})"
        self.named.add((heading, who))
        for word in ("called_at", "lines", "places"):
            self.places(heading, row.get(word) or (), file)
        if isinstance(shown := row.get("proof"), list):  # the lines of a finding as a model gets them, each with its file
            self.named.update((f"{heading}, proof of {who}", f"{each['path']}:{each['line']}") for each in shown)
        for milder in (row.get("also_at") or {}).values():
            self.places(heading, milder, file)
        if isinstance(line, int):
            self.named.add((heading, by_line))
        for word, said in row.items():
            self.fields[heading, who, word] = json.dumps(said, sort_keys=True)


def _is_acted_on(heading: str, field: str, before: str, after: str, tier: str | None) -> bool:
    if field == "dead_status":
        return before in ('"alive"', "alive", "null") and after not in ('"alive"', "alive", "null")
    if heading == "tiers":
        return field in ("why", "unread") and tier in SAID_TO_BREAK
    return ("findings" in heading or heading == "flags") and field in OF_A_FINDING


#: How surely a test runs what was asked about, the least first: it is only named like it, it may, it does
SURE = ("by its name", "it may", "for certain")


def _runs_it(told: Told, who: str) -> str:
    if told.fields.get(("tests", who, "reason")) == '"name"':
        return SURE[0]
    return SURE[1] if told.fields.get(("tests", who, "may")) == "true" else SURE[2]


def fields(name: str, before: Told, after: Told, notes: Notes) -> Iterator[Fault]:
    rows = {(heading, who) for heading, who, _ in before.fields} & {(heading, who) for heading, who, _ in after.fields}
    for who in sorted(who for heading, who in rows if heading == "tests"):
        was, now = (_runs_it(side, who) for side in (before, after))
        if SURE.index(now) < SURE.index(was):
            yield Fault("said otherwise", f"{name}: {who}", f"a test that runs it: {was} -> {now}")
    for heading, who, field in sorted(before.fields.keys() | after.fields.keys()):
        said, now = (side.fields.get((heading, who, field), "nothing") for side in (before, after))
        if now == said or (heading, who) not in rows:
            continue
        if _is_acted_on(heading, field, said, now, after.tiers.get(who)):
            yield Fault("said otherwise", f"{name}: {who}", f"{field}: {said[:160]} -> {now[:160]}")
        else:
            notes.seen[f"{field} of a row that says something else"].append(f"{name}: {who} | {said[:80]} -> {now[:80]}")
    rows_are_the_same = before.tiers == after.tiers and before.named == after.named
    for word, many in before.counts.items():
        now = after.counts.get(word)
        beside = f"rows of {word.rpartition(', ')[2]}"
        off, off_now = (many - before.counts[beside], (now or 0) - after.counts.get(beside, 0)) if beside in before.counts else (0, 0)
        if now != many and (rows_are_the_same or off != off_now):
            yield Fault("count", f"{name}: {word}", f"{many} -> {now}, and the rows beside it do not say so")


def _pushed_out(before: dict[str, Any], after: dict[str, Any], old: Told, young: Told) -> set[str]:
    """The names whose lines an answer does not look for any more because others are nearer now: it looks for those of so many names and lists the rest.
    With as many names in it as before, it has to look for as many."""
    was, now = ({*(side.get("not_looked_at") or ())} for side in (before, after))
    names, names_now = (len({name_of(who) for who in side.tiers}) for side in (old, young))
    return now - was if len(now) - len(was) <= names_now - names else set()


def answers(base: dict[str, Any], new: dict[str, Any], notes: Notes) -> Iterator[Fault]:
    def each(side: dict[str, Any], word: str) -> dict[str, Any]:
        whole = side["answers"].get("the whole project") or {}
        of_a_commit = {name: said for name, said in side["answers"].items() if name != "the whole project"}
        return whole | (new.get("moved") or {}).get(word, {}) | of_a_commit  # the new side has asked both where the links moved

    was, now = each(base, "base"), each(new, "new")
    leads = _leads(new["graph"])
    is_new = new["graph"]["nodes"].keys() - (base["graph"] or {"nodes": {}})["nodes"].keys()

    def has_its_link(place: str, name: str) -> bool:
        """Whether the line leads to a symbol of this *name* that was there before. A new one has to lead on to such a one: ``const Bar = load(..)``
        made ``<Bar/>`` a use of that constant, and who asks for ``Bar`` itself did not see the line any more."""
        file, _, line = place.rpartition(":")
        ahead = leads.get((file, int(line)), {}) if line.isdigit() else {}
        found = {*ahead}.union(*(leads.get(symbol, {}) for _, symbol in _new_ones(ahead, leads, is_new, 0.0) if name_of(symbol) == name))
        return any(name_of(symbol) == name and symbol not in is_new for symbol in found)

    let_go: dict[str, set[str]] = defaultdict(set)
    for name in sorted({**was, **now}, key=lambda name: name.startswith("mcp ")):  # the same in words comes after
        before, after = was.get(name) or {}, now.get(name) or {}
        if "crash" in after and "crash" not in before:
            yield Fault("ended", name, after["crash"][-400:])
        if "crash" in after and "crash" in before:
            notes.seen[NEITHER[1]].append(f"{name} | {after['crash'].strip().splitlines()[-1][:200]}")
        if not before or not before.keys().isdisjoint(NO_ANSWER) or "crash" in after:
            continue
        if NO_CHECKS in (ends := [side["ran"].get(name, side["ran"].get(QUESTIONS, {})).get("end") for side in (base, new)]):
            # What the other side finds is no fault of it, and the rest of the answer stands
            before, after = ({word: said for word, said in side.items() if word != "findings"} for side in (before, after))
        if ends[1] not in ("ok", NO_CHECKS):
            continue  # told above, as what it is
        if not after or "none" in after:
            yield Fault("answer", name, f"no answer any more: {after.get('none', '')[-200:]}")
            continue
        notes.many["answers"] += 1
        old, young = Told(before), Told(after)
        notes.many[THE_SAME] += (old.tiers, old.named, old.fields, old.counts) == (young.tiers, young.named, young.fields, young.counts)
        if len(young.tiers) > max(len(old.tiers) * WIDER, len(old.tiers) + SYMBOLS):
            yield Fault("wider", name, f"{len(old.tiers)} -> {len(young.tiers)} symbols in the answer")
        for who, tier in old.tiers.items():
            if (other := young.tiers.get(who)) is not None and TIERS.index(other) > TIERS.index(tier):
                yield Fault("tier", f"{name}: {who}", f"{tier} -> {other}", who)
        for who, tier in young.tiers.items():
            if tier in SAID_TO_BREAK and old.tiers.get(who) not in TIERS[: TIERS.index(tier) + 1]:
                yield Fault("harsher", f"{name}: {who}", f"{old.tiers.get(who, 'not told')} -> {tier}", who)
        for heading, what in sorted(young.named - old.named):
            if heading in SAYS_IT_FAILS:
                yield Fault("harsher", f"{name}: {what}", f"new under {heading!r}", what)
        for heading, what in young.named - old.named:
            notes.more[_reason(Fault("answer", name, f"new under {heading!r}", what))[1]].add(what)
        still = {what for _, what in young.named}
        pushed_out = _pushed_out(before, after, old, young)
        asked = before.get("symbol")
        its_name = asked.get("name", "") if isinstance(asked, dict) else ""
        for heading, what in sorted(old.named - young.named):
            under, _, of = heading.partition(", ")
            is_linked = under == LEFT and has_its_link(what, of or its_name)
            if under == "one_of_several" and not any(left == f"{LEFT}, {of}" for left, _ in young.named):
                let_go[name].add(f"`{of}`")  # it is the id to ask by about a line that has only the name, and there is none
                continue
            if of in pushed_out or is_linked or what in let_go[name.removeprefix("mcp ")]:
                notes.many["lines and symbols that an answer has no more, for a link or for a nearer name"] += 1
                let_go[name].add(what)
                continue
            other = STILL if what in still else ""
            yield Fault("answer", f"{name}: {what}", f"no more under {heading!r}{other}", what)
        yield from fields(name, old, young, notes)


def certain(base: dict[str, Any], new: dict[str, Any], known: dict[str, str], notes: Notes) -> Iterator[Fault]:
    """What the new version says for certain about a commit that people merged: that a caller breaks, that something is an error. Merged code compiles and
    its callers were changed with it, so each such word is false, whoever said it first. What both say wrongly is seen here alone, and stands apart: it is
    a fault of the present version. *known*: those that were read, ``project | commit | what``, each true or false.
    A true one that the new version says no more is gone from its answer, and :func:`answers` tells it."""
    for name, said in new["answers"].items():
        if (commit := re.match(r"[0-9a-f]{12}(?=, )", name)) is None or not said:
            continue
        rows = [row["id"] for row in (said.get("tiers") or {}).get("will_break", ())]
        for what in rows + _errors(said):
            if (read := known.get(f"{new['project']} | {commit[0]} | {what}")) is not None:
                notes.many[f"said for certain of merged code, and read: {read}"] += 1
            else:
                before = base["answers"].get(name) or {}
                is_old = what in _errors(before) or what in [row["id"] for row in (before.get("tiers") or {}).get("will_break", ())]
                kind = "false for certain, and the present version says it, too" if is_old else "false for certain"
                yield Fault(kind, f"{name}: {what}", "merged code compiles, and it is said to break", what)


def _errors(said: dict[str, Any]) -> list[str]:
    return [f"{f.get('rule')} {f.get('symbol')}" for f in said.get("findings") or () if f.get("severity") == "error"]


def judged(base: dict[str, Any], new: dict[str, Any], known: dict[str, str] | None = None) -> tuple[list[Fault], Notes]:
    notes = Notes()
    found = [*endings(base, new, notes), *costs(base, new, notes), *complaints(base, new)]
    if known is not None:
        found += certain(base, new, known, notes)
    if new.get("graph"):
        found += [*updates(base, new, notes), *answers(base, new, notes)]
        if base.get("graph"):  # it can be the new version that repairs the build
            found += [*links(base, new, notes), *symbols(base, new, notes)]
            if not notes.many["answers"]:
                found.append(Fault("ended", "the answers", "not one was compared"))
    return found, notes


class Named(NamedTuple):
    """A line with which a change says what it means to do: ``project | what | where | why | how many``, where and why as patterns. The number has to be
    right: one more or less is something that nobody has looked at."""

    project: str
    what: str
    where: str
    why: str
    many: int

    def covers(self, project: str, fault: Fault) -> bool:
        return (
            fault.what != "ended"
            and (project, fault.what) == self[:2]
            and fnmatchcase(fault.where, self.where)
            and fnmatchcase(fault.said, self.why)
        )

    @classmethod
    def read(cls, line: str) -> Named:
        """A line that would cover all of a project, or of all projects, says nothing."""
        parts = [each.strip() for each in line.split("|")]
        if len(parts) != 5 or not parts[4].isdigit():
            raise SystemExit(f"project | what | where | why | how many: {line!r}")
        project, what, where, why, many = parts
        said = cls(project, what, where, why, int(many))
        words = re.findall(r"[\w-]{3,}", f"{said.where} {said.why}")
        if "*" in said.project + said.what or not words or (said.where, said.why) == ("*", "*"):
            raise SystemExit(f"it has to name one project, one thing, and a place or a reason: {line!r}")
        return said


def _first(fault: Fault) -> int:
    """What a reader has to see first: what ends in an error, what has no answer any more, what is said to break, and what an answer has nowhere now."""
    if fault.what == "ended":
        return -1 if fault.said != NOT_RUN else 0  # what crashed, before what could not be asked for that
    if fault.said.startswith("no answer"):
        return 1
    return 2 if fault.what in ("wider", "harsher", "tier") else 4 if fault.said.endswith(STILL) else 3


def _text(fault: Fault, texts: dict[str, str]) -> str:
    """The line that a fault is about: of an answer about a commit the one at that commit, of a link the first of its places."""
    if fault.thing:
        commit = re.match(r"[0-9a-f]{12}(?=, )", fault.where)
        return texts.get(f"{commit[0]}:{fault.thing}" if commit else fault.thing, "")
    line = re.search(r"\blines? \[?(\d+)", fault.said)
    return texts.get(f"{_file(fault.where.partition(' ')[2])}:{line[1]}", "") if line and " => " in fault.where else ""


def _reason(fault: Fault) -> tuple[int, str, str]:
    """How urgent it is, why it is told, and by whom: ``no more under 'handed_on'`` of ``Cart``; of a link its kind."""
    if not fault.thing:
        return _first(fault), fault.where.partition(" ")[0] if " => " in fault.where else "", ""
    of = re.fullmatch(r"(no more under '|new under ')([^',]+), ([^']+)('.*)", fault.said)
    return (_first(fault), of[1] + of[2] + of[4], of[3]) if of else (_first(fault), fault.said, "")


def told(what: str, faults: list[Fault], texts: dict[str, str], many: int) -> Iterator[str]:
    """The faults of one kind by their reason, each thing once and with the text of its line: 21,000 rows were 476 lines, and those were a few forms of
    code. What an answer has nowhere any more is first. Of each reason some are drawn, each of another symbol as long as there is one."""
    by_reason: dict[tuple[int, str], dict[str, dict[str, list[Fault]]]] = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    for fault in faults:
        first, reason, of = _reason(fault)
        by_reason[first, reason][of][fault.thing or f"{fault.where} | {fault.said}"].append(fault)
    different = sum(len(things) for ofs in by_reason.values() for things in ofs.values())
    yield f"-- {what}: {len(faults)}" + (f", {different} of them different" if different < len(faults) else "")
    for (_, reason), ofs in sorted(by_reason.items(), key=lambda each: (each[0][0], -sum(map(len, each[1].values())), each[0][1])):
        if reason:
            yield f"   {reason}: {sum(map(len, ofs.values()))}"
        shown = _drawn(sorted(ofs), many)
        for of in sorted(shown, key=lambda of: (-len(ofs[of]), of)):
            things = ofs[of]
            if of:
                yield f"      of {of}: {len(things)}"
            for thing in _drawn(list(things), max(3, many // len(shown))):
                fault, more = things[thing][0], len(things[thing]) - 1
                text = _text(fault, texts)
                asked = (
                    f"   (in: {fault.where.removesuffix(f': {thing}')}" + (f", and {more} more)" if more else ")") if fault.thing else ""
                )
                yield f"         {' '.join(thing.split())}" + (f"  `{text}`" if text else "") + asked
        if len(shown) < len(ofs):
            yield f"      and of {len(ofs) - len(shown)} more, see all.txt"


def parts(path: Path) -> list[dict[str, Any]]:
    """The records of a side: one of a real project, one for each kind of code that was made for it."""
    said = json.loads(gzip.decompress(path.read_bytes()))
    return said if isinstance(said, list) else [said]


def _known(lines: list[str] | None = None) -> dict[str, str]:
    if lines is None:
        lines = (Path(__file__).resolve().parent / "certain.txt").read_text().splitlines()
    known: dict[str, str] = {}
    for line in lines:
        if not line.strip() or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("|", 3)]
        if len(parts) != 4 or not all(parts) or parts[2] not in ("true", "false") or not re.fullmatch("[0-9a-f]{12}", parts[1]):
            raise SystemExit(f"project | commit, 12 signs | true or false | what: {line!r}")
        project, commit, read, what = parts
        if known.setdefault(f"{project} | {commit} | {what}", read) != read:
            raise SystemExit(f"it is said to be true and to be false: {line!r}")
    return known


def _step(fault: Fault, side: dict[str, Any]) -> str:
    """The step that took so long: what is said of all questions together is of the one that asks them."""
    return fault.where if fault.where in side["ran"] else QUESTIONS


def one(base: dict[str, Any], new: dict[str, Any], again: list[dict[str, Any]], names: list[Named], many: int) -> tuple[list[Fault], int]:
    """Prints what speaks against the new version in one project, and gives it with how the program should end."""
    found, notes = judged(base, new, None if ": " in base["project"] else _known())  # the callers of what is made are broken on purpose
    if again:  # what is slow in one of two runs only was the machine
        slow = {(f.what, f.where) for f in costs(again[0], again[1], Notes())}
        # A step that the second run could not measure has nothing that clears it
        twice = {step for step, how in again[0]["ran"].items() if how["end"] == again[1]["ran"].get(step, {}).get("end") == "ok"}
        once = [f for f in found if f.is_measured and (f.what, f.where) not in slow and _step(f, base) in twice]
        once.sort(key=lambda f: -float((re.search(r"-> ([\d.]+)", f.said) or ["", "0"])[1]))
        if once:
            notes.slowest["slow or large in one of two runs only"] = [f"{f.what} | {f.where} | {f.said}" for f in once]
        found = [f for f in found if f not in once]
    project = base["project"]
    names = [name for name in names if name.project == project]
    left = sorted((fault for fault in found if not any(name.covers(project, fault) for name in names)), key=_first)
    print(f"== {project}: {len(left)} against it, {len(found) - len(left)} named by the change")
    for line in notes.lines():
        print(f"   {line}")
    for name in names:
        covered = [fault for fault in found if name.covers(project, fault)]
        print(f"-- named by the change, {name.what} | {name.where} | {name.why}: {len(covered)}, some of them")
        for fault in _drawn(covered):
            print(f"   {fault.where} | {fault.said}")
        if len(covered) != name.many:
            said = f"the change says {name.many}, and it is {len(covered)}"
            left.insert(0, Fault("named", f"{name.what} | {name.where} | {name.why}", said))
    texts = base.get("texts", {}) | new.get("texts", {})
    for what in dict.fromkeys(fault.what for fault in left):
        print(*told(what, [fault for fault in left if fault.what == what], texts, many), sep="\n")
    left_out = [Fault("only told", word, each) for word, found in notes.slowest.items() for each in found]
    left_out += [Fault("on neither side", *each.split(" | ", 1)) for word in NEITHER for each in notes.seen[word]]
    return left + left_out, 0 if not left else 3 if any(fault.is_measured for fault in left) and not again else 1


def main() -> int:
    asked = argparse.ArgumentParser()
    asked.add_argument("base", type=Path)
    asked.add_argument("new", type=Path)
    asked.add_argument("--named", type=Path, nargs="*", default=[])
    asked.add_argument("--again", type=Path, nargs=2)
    asked.add_argument("--shown", type=int, default=12)
    asked.add_argument("--all", type=Path)
    asked.add_argument("--slow", type=Path)
    args = asked.parse_args()
    lines = [line for path in args.named for line in path.read_text().splitlines() if "|" in line and not line.startswith("#")]
    names = [Named.read(line) for line in lines]
    base, new = ({part["project"]: part for part in parts(path)} for path in (args.base, args.new))
    if base.keys() != new.keys():
        print(f"-- ended: not the same projects on both sides: {sorted(base.keys() ^ new.keys())}")
        return 1
    again = [{part["project"]: part for part in parts(path)} for path in args.again or ()]
    everything, ends, slow = [], {0}, {}
    for project in base:
        left, end = one(base[project], new[project], [side[project] for side in again if project in side], names, args.shown)
        if steps := sorted({_step(fault, base[project]) for fault in left if fault.is_measured}):
            slow[project] = steps
        everything += [f"{project} | {fault.what} | {fault.where} | {fault.said}\n" for fault in left]
        ends.add(end)
    if args.all:
        args.all.write_text("".join(everything))
    if args.slow:
        args.slow.write_text(json.dumps(slow))
    return 3 if 3 in ends else max(ends)  # what was measured is measured once more, whatever else there is


if __name__ == "__main__":
    sys.exit(main())
