"""Holds what a new version of code-intel does with a real project beside what the present one does::

    python eval/gate/judge.py BASE.json.gz NEW.json.gz [--named FILE ...] [--again BASE.json.gz NEW.json.gz]

Both files are of :mod:`side`. It ends with 1 where something that worked is gone, less sure, slower or ends in an error, and where the new version says
for certain what the present one does not: a link, a caller that will break. It ends with 3 where nothing but seconds or memory speaks against the new
version, which a second run of both on one machine settles (*--again*), and with 0 otherwise.

A change that means it names it: a line ``project | what | pattern`` in a FILE, as ``tokio | link | CALLS * => src/lib.rs:Bus.*``. What each line covers
is counted and some of it printed, for whoever reads the change. A command that did not end, and a side without its answers, are never named away."""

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
from typing import Any, NamedTuple

#: What two runs of one version differ by at most, and what nobody notices
SLOWER, SECONDS = 1.3, 2.0
LARGER, MIB = 1.25, 100
#: From here on a link is shown as certain (code_intel.graph.CONFIDENT)
CERTAIN = 0.8
TIERS = ("will_break", "may_not_fit", "uses_it", "likely_affected", "may_need_testing")
SAID_TO_BREAK = TIERS[:2]
#: What stands there is told to be wrong
SAYS_IT_FAILS = ("findings", "removed", "dead_code", "removed, referenced_by")
#: Of an answer: how it was reached, and sums of what stands in it anyway
ASIDE = ("counts", "count", "elapsed_ms", "spec", "symbol", "test_commands", "files", "depth", "footer", "top_files")


class Fault(NamedTuple):
    what: str
    where: str
    said: str

    @property
    def is_measured(self) -> bool:
        return self.what in ("seconds", "memory")


def endings(base: dict[str, Any], new: dict[str, Any]) -> Iterator[Fault]:
    """How the commands ended, before anything that they said: a side that crashed has no users, and that is no answer."""
    for name, was in base["ran"].items():
        if name not in new["ran"]:
            yield Fault("ended", name, "it did not run on the new side")
        elif (now := new["ran"][name])["end"] != "ok" and was["end"] == "ok":
            yield Fault("ended", name, f"{now['end']} after {now['wall']} s: {now.get('why', '')[-400:]}")
    for name in new["ran"].keys() - base["ran"].keys():
        yield Fault("ended", name, "it did not run on the present side")
    if base["ran"].get("build", {}).get("end") != "ok":
        yield Fault("ended", "build", "the present side has no graph, so nothing is compared")


def costs(base: dict[str, Any], new: dict[str, Any]) -> Iterator[Fault]:
    for name, was in base["ran"].items():
        now = new["ran"].get(name, {})
        if was["end"] != "ok" or now.get("end") != "ok":
            continue
        if now["cpu"] > was["cpu"] * SLOWER + SECONDS:
            yield Fault("seconds", name, f"{was['cpu']} -> {now['cpu']} s of the processor")
        if now["mib"] > was["mib"] * LARGER + MIB:
            yield Fault("memory", name, f"{was['mib']} -> {now['mib']} MiB")


def complaints(base: dict[str, Any], new: dict[str, Any]) -> Iterator[Fault]:
    """What a command that ended well said of an error on the way."""
    for name, now in new["ran"].items():
        known = set(base["ran"].get(name, {}).get("complaints", ()))
        for each in now.get("complaints", ()):
            if each not in known and now["end"] == "ok":
                yield Fault("complaint", name, each)


def _file(symbol: str) -> str:
    return symbol.split(":", 1)[0]


def _shown(link: str) -> str:
    kind, user, target = link.split("\t")
    return f"{kind} {user} => {target}"


def links(base: dict[str, Any], new: dict[str, Any], notes: Counter[str]) -> Iterator[Fault]:
    """Each link that is gone or less sure. One is not gone where the same line leads to the same symbol still, from another user or by another kind of
    link: a function in a function that is a symbol now takes over the calls in it."""
    was, now = base["graph"]["links"], new["graph"]["links"]
    at: dict[tuple[str, int, str], float] = defaultdict(float)
    for link, (sure, lines, _) in now.items():
        _, user, target = link.split("\t")
        for line in lines:
            at[_file(user), line, target] = max(at[_file(user), line, target], sure)
    before: dict[tuple[str, int, str], float] = defaultdict(float)
    for link, (sure, lines, _) in was.items():
        _, user, target = link.split("\t")
        for line in lines:
            before[_file(user), line, target] = max(before[_file(user), line, target], sure)
    for link, (sure, lines, _) in now.items():
        if sure < CERTAIN or was.get(link, [0.0])[0] >= CERTAIN:
            notes["uncertain links that are new"] += link not in was
            continue
        _, user, target = link.split("\t")
        if link in was:
            yield Fault("surer", _shown(link), f"{was[link][0]} -> {sure}, lines {lines[:8]}")
        elif not lines or any(before.get((_file(user), line, target), 0.0) < CERTAIN for line in lines):
            yield Fault("new link", _shown(link), f"{sure}, lines {lines[:8]}")
    for link, (sure, lines, _) in was.items():
        if link in now:
            if now[link][0] < sure:
                yield Fault("less sure", _shown(link), f"{sure} -> {now[link][0]}")
            for line in sorted({*lines} - {*now[link][1]}):
                yield Fault("line of a link", _shown(link), f"line {line}")
            continue
        _, user, target = link.split("\t")
        if lines and all(at.get((_file(user), line, target), 0.0) >= sure for line in lines):
            notes["links with another user in the same line"] += 1
            continue
        yield Fault("link", _shown(link), f"{sure}, lines {lines[:8]}")
    for symbol in sorted(base["graph"]["nodes"].keys() - new["graph"]["nodes"].keys()):
        yield Fault("symbol", symbol, "it is in the graph no more")
    for note in sorted(set(new["graph"]["nowhere"]) - set(base["graph"]["nowhere"])):
        yield Fault("a note names no symbol", note.replace("\t", " "), "")


def updates(base: dict[str, Any], new: dict[str, Any], notes: Counter[str]) -> Iterator[Fault]:
    for name, was in base["updates"].items():
        now = new["updates"].get(name)
        if now is None or "gone" not in now:
            yield Fault("ended", f"update, {name}", "nothing to compare")
            continue
        if now["mode"] != "incremental":
            yield Fault("ended", f"update, {name}", f"it was no update but a build: {now['mode']}")
        for word in ("gone", "new", "says something else", "symbols"):
            known = set(was.get(word, ()))
            notes[f"updates of the present side, {word}"] += len(known)
            for each in now[word]:
                if each not in known:
                    yield Fault("update", f"{name}, {word}", each.replace("\t", " "))


def told(answer: Any) -> tuple[dict[str, str], set[tuple[str, str]]]:
    """Of an answer the tier of each symbol, and each thing that it names, with its heading: a symbol, and a line of a file."""
    tiers: dict[str, str] = {}
    named: set[tuple[str, str]] = set()

    def places(heading: str, found: Any, file: str) -> None:
        for each in found:
            line = each[0] if isinstance(each, list) and each else each
            if isinstance(line, int):
                named.add((heading, f"{file}:{line}"))

    def read(heading: str, found: Any) -> None:
        if isinstance(found, list):
            for each in found:
                read(heading, each)
        elif isinstance(found, dict):
            file = found.get("file_path") or found.get("path")
            if file is None:
                for word, each in found.items():
                    if word not in ASIDE:
                        read(f"{heading}, {word}" if heading else word, each)
                return
            who = found.get("id") or found.get("name")
            if who is not None:
                named.add((heading, str(who)))
            for word in ("called_at", "lines", "places"):
                places(heading, found.get(word) or (), file)
            for milder in (found.get("also_at") or {}).values():
                places(heading, milder, file)
            if isinstance(line := found.get("line"), int):
                named.add((heading, f"{file}:{line}"))
        elif isinstance(found, str) and heading:
            named.add((heading, found))

    for word, found in answer.items():
        if word == "tiers":
            for tier, rows in found.items():
                for row in rows:
                    tiers[row["id"]] = tier
                    read("tiers", row)
        elif word not in ASIDE:
            read(word, found)
    return tiers, named


def answers(base: dict[str, Any], new: dict[str, Any], notes: Counter[str]) -> Iterator[Fault]:
    def each(side: dict[str, Any]) -> dict[str, Any]:
        whole = side["answers"].get("the whole project") or {}
        return whole | {name: said for name, said in side["answers"].items() if name != "the whole project"}

    was, now = each(base), each(new)
    for name, before in was.items():
        after = now.get(name)
        if before is None or "crash" in before:
            continue
        if after is None or "crash" in after:
            yield Fault("ended", name, (after or {}).get("crash", "no answer")[-400:])
            continue
        notes["answers"] += 1
        (tiers, named), (tiers_now, named_now) = told(before), told(after)
        for who, tier in tiers.items():
            if (other := tiers_now.get(who)) is not None and TIERS.index(other) > TIERS.index(tier):
                yield Fault("tier", f"{name}: {who}", f"{tier} -> {other}")
        for who, tier in tiers_now.items():
            if tier in SAID_TO_BREAK and tiers.get(who) not in TIERS[: TIERS.index(tier) + 1]:
                yield Fault("harsher", f"{name}: {who}", f"{tiers.get(who, 'not told')} -> {tier}")
        for heading, what in sorted(named_now - named):
            if heading in SAYS_IT_FAILS:
                yield Fault("harsher", f"{name}: {what}", f"new under {heading!r}")
        still = {what for _, what in named_now}
        for heading, what in sorted(named - named_now):
            yield Fault(
                "answer", f"{name}: {what}", f"no more under {heading!r}" + (", under another heading still" if what in still else "")
            )


def judged(base: dict[str, Any], new: dict[str, Any]) -> tuple[list[Fault], Counter[str]]:
    notes: Counter[str] = Counter()
    found = [*endings(base, new), *costs(base, new), *complaints(base, new)]
    if base.get("graph") and new.get("graph"):
        found += [*links(base, new, notes), *updates(base, new, notes), *answers(base, new, notes)]
        if not notes["answers"]:
            found.append(Fault("ended", "the answers", "not one was compared"))
    return found, notes


class Named(NamedTuple):
    """A line with which a change says what it means to do."""

    project: str
    what: str
    pattern: str

    def covers(self, project: str, fault: Fault) -> bool:
        return fault.what != "ended" and (project, fault.what) == self[:2] and fnmatchcase(fault.where, self.pattern)

    @classmethod
    def read(cls, line: str) -> Named:
        """A line that would cover all of a project, or of all projects, says nothing."""
        said = cls(*(each.strip() for each in line.split("|", 2)))
        if "*" in said.project or "*" in said.what or not re.search(r"[\w-]{2,}[/.:][\w-]{2,}", said.pattern):
            raise SystemExit(f"it has to name one project, one thing and a path or a symbol: {line!r}")
        return said


def _read(path: Path) -> dict[str, Any]:
    return json.loads(gzip.decompress(path.read_bytes()))


def main() -> int:
    asked = argparse.ArgumentParser()
    asked.add_argument("base", type=Path)
    asked.add_argument("new", type=Path)
    asked.add_argument("--named", type=Path, nargs="*", default=[])
    asked.add_argument("--again", type=Path, nargs=2)
    asked.add_argument("--shown", type=int, default=25)
    args = asked.parse_args()
    base, new = _read(args.base), _read(args.new)
    found, notes = judged(base, new)
    if args.again:  # what is slow in one of two runs only was the machine
        slow = {(f.what, f.where) for f in costs(*map(_read, args.again))}
        found = [f for f in found if not f.is_measured or (f.what, f.where) in slow]
    lines = [line for path in args.named for line in path.read_text().splitlines() if line.count("|") >= 2 and not line.startswith("#")]
    names = [Named.read(line) for line in lines]
    project = base["project"]
    left = [fault for fault in found if not any(name.covers(project, fault) for name in names)]
    print(f"== {project}: {len(left)} against it, {len(found) - len(left)} named by the change")
    print("   " + ", ".join(f"{word} {many}" for word, many in sorted(notes.items())))
    for name in names:
        if covered := [fault for fault in found if name.covers(project, fault)]:
            print(f"-- named by the change, {name.what} | {name.pattern}: {len(covered)}, some of them")
            for fault in random.Random(0).sample(covered, min(10, len(covered))):
                print(f"   {fault.where} | {fault.said}")
    for what, many in Counter(fault.what for fault in left).most_common():
        print(f"-- {what}: {many}")
        for fault in [fault for fault in left if fault.what == what][: args.shown]:
            print(f"   {fault.where} | {fault.said}")
    return 0 if not left else 3 if all(fault.is_measured for fault in left) and not args.again else 1


if __name__ == "__main__":
    sys.exit(main())
