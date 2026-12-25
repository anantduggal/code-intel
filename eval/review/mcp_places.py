"""Every place code-intel's MCP replies showed a reviewing model, one row per place, for the blind noise audit of
code-intel's answers. It sits beside tools/review_places.py, which covers the review JSON (findings, facts,
review_context flags, the reach walk).

A model reviewing a change with code-intel's MCP server (``code-intel serve``), or with the review's own graph tools
(``code-intel review --graph-tools``), reads each tool's reply. The calls are read by
:func:`eval.review.draw_valid.calls`, the reader the draw-validity check counts with, so the audit and the check agree
on what a call is. Every place a reply names becomes one row, in the answer audit's from-places shape, as
review_places writes it:

- ``item``: ``case``, ``path``, ``line`` (None for a file named without a line), ``side`` ("RIGHT": the replies read
  the change's head) and ``text``: only the facts the reply states about that place, in neutral words. No tool name,
  section heading, rank or score.
- ``key``: ``strata`` (``mcp/<tool>:<section>``), ``rules`` (none), ``span`` and ``occurrences``. Each occurrence has
  ``generator`` "mcp", ``check`` (the tool), ``section``, ``stratum``, ``pr``, ``draw``, ``call``, ``rank`` (in its
  section of that reply) and ``source``.

Rows are deduped per (case, path, line, text, side), keeping every occurrence. review_context replies are counted,
not listed: their flags are review_places' review_context source. Failed calls and code-intel CLI runs are counted
too. A reply's text is the only input. The parse follows the replies' formats: ``[path:line]`` rows, ``(path:line)``
places, a file heading over ```name`:line`` rows, ``depth N:`` rows, file lists. A place in a section it does not know
is still a row, in that tool's ``other`` section.

usage: python -m eval.review.mcp_places MANIFEST.jsonl OUT_DIR [--gold GOLD.json]
  MANIFEST: one line per run: {"case": "c001", "draw": <any>, and "events": "<a codex --json event file, or a
            CODE_INTEL_CODEX_EVENTS folder: each <draw>-<attempt>.jsonl is that draw>" or "stream": "<a claude
            stream-json file>"}
  GOLD:     {"c001": ["<gold path>", ...]} (optional), for STRATA.json's bug_file
  OUT_DIR:  places.jsonl and STRATA.json, as review_places writes them, where a reply is one tool call's answer and
            a stratum's replies are its tool's calls; CALLS.json holds the calls per tool, failed and skipped calls,
            counts only.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eval.review.draw_valid import SERVERS, Call, calls

J = dict[str, Any]

#: Tools whose reply is counted, not listed: review_context's flags are review_places' own source.
COUNTED_ONLY = frozenset({"review_context"})
ALIASES = {"query": "search"}

_FILE = r"(?:[\w.@+-]+/)*[\w.@+-]+\.[A-Za-z]\w*"
_BRACKET = re.compile(rf"\[(?P<path>{_FILE}):(?P<line>\d+)(?:-(?P<end>\d+))?\]")
_PAREN = re.compile(rf"\((?P<path>{_FILE}):(?P<line>\d+)(?:-(?P<end>\d+))?\)")
_BARE = re.compile(rf"(?<![\w/.\[(:`])(?P<path>{_FILE}):(?P<line>\d+)(?:-(?P<end>\d+))?")
_FILE_ALONE = re.compile(rf"^\s*(?:[-*]\s+)?(?P<path>{_FILE})\s*$")
#: an impact row under a file heading: - `name`:line -- calls it directly
_TICKED = re.compile(r"^\s*[-*]\s+`(?P<name>[^`]+)`:(?P<line>\d+)\s*(?:--\s*(?P<rest>.*))?$")
#: the review's graph tools: an id, two spaces, (path:line); a row may start with its depth and "test"
_RELAY_ROW = re.compile(
    rf"^\s*(?:(?P<depth>\d+)\s+)?(?P<test>test\s+)?(?:(?P<how>uses|used by)\s+)?(?P<id>\S+)\s+\((?P<path>{_FILE})(?::(?P<line>\d+))?\)(?P<tail>.*)$"
)
_RELAY_LABEL = re.compile(r"^(?P<label>callers|callees|subclasses|parents|used as a type by|tests that call it) \(\d+\):$")
#: the lines that have a name and no link in the graph; and what a user does with the subject, where that is no call
_STANDS_IN = re.compile(r"\bstands in \d+ (?:more )?lines\b")
_NO_CALL = re.compile(r"  (?!calls it,)[a-z][\w ]* it\b")
#: `callers`: what comes after those that call it, and a line of code of the row above
_USES = re.compile(r"\d+ (?:refers? to it in other ways|more imports? it|(?P<named>more lines? of code names?))\b")
_CODE_LINE = re.compile(r"^ +\d+ \| ")
_NUMBERED = re.compile(r"^\s*(?:\d+\.|[-*])\s+")
_DEPTH = re.compile(r"\bdepth (\d+)\b")
_HOPS = re.compile(r"\((direct caller|\d+ hops?)(?: via [^)]*)?\)")
_MATCHED = re.compile(r"\bmatched:\s*(?P<words>[^-]+?)\s*(?:--|$)")


# -- reading the calls -------------------------------------------------------------------------------------------------

#: a CODE_INTEL_CODEX_EVENTS file: <draw>-<attempt>.jsonl
_EVENT_FILE = re.compile(r"^(\d+)-\d+$")


def _decoded(lines: Iterable[str]) -> Iterator[Any]:
    for line in lines:
        try:
            yield json.loads(line)
        except ValueError:
            continue


def runs_of(entry: J) -> list[tuple[Any, list[Call]]]:
    """(draw, its calls) of one manifest line: its ``events`` file, each file of an ``events`` folder (the draw from
    the file's name), or its ``stream``."""
    if entry.get("stream"):
        return [(entry.get("draw"), list(calls(Path(entry["stream"]).read_text().splitlines(), SERVERS, "claude")))]
    if not entry.get("events"):
        return []
    src = Path(entry["events"])
    if not src.is_dir():
        return [(entry.get("draw"), list(calls(src.read_text().splitlines(), SERVERS, "codex")))]
    by_draw: dict[Any, list[Call]] = defaultdict(list)
    for f in sorted(src.glob("*.jsonl")):
        m = _EVENT_FILE.match(f.stem)
        by_draw[int(m[1]) if m else f.stem].extend(calls(f.read_text().splitlines(), SERVERS, "codex"))
    return sorted(by_draw.items(), key=lambda kv: str(kv[0]))


# -- the places of one reply -------------------------------------------------------------------------------------------


@dataclass
class Place:
    path: str
    line: int | None
    end: int | None
    text: str
    section: str
    rank: int


def _section(tool: str, heading: str) -> str:
    """The section a heading opens, by what it is about (the words of the replies' own headings)."""
    h = heading.lower().lstrip("#").strip()
    if tool == "search":
        return "results"
    if h.startswith("next steps"):
        return "next-steps"
    for word, name in (
        ("unmapped", "unmapped"),
        ("detected changes", "changed"),
        ("callers", "callers"),
        ("callees", "callees"),
        ("calls ", "callees"),
        ("tests that call", "callers"),
        ("subclass", "subclasses"),
        ("parent", "parents"),
        ("used as a type", "used-as-type"),
        ("affects", "dependents"),
        ("dependents", "dependents"),
        ("will break", "will-break"),
        ("likely affected", "likely-affected"),
        ("may need testing", "may-need-testing"),
    ):
        if word in h:
            return name
    return "definition" if tool == "context" and heading.startswith("# ") else "other"


def _who(name: str, kind: str, path: str, line: int | None) -> str:
    where = f"{path}:{line}" if line else path
    if name and kind:
        return f"{name} ({kind}, {where})"
    return f"{name} ({where})" if name else where


def _fact(tool: str, section: str, subject: str, who: str, row: str) -> str:
    """What the reply states about one place, as a sentence that names no tool, heading, rank or score."""
    s = f"`{subject}`" if subject else "the symbol asked about"
    depth = _DEPTH.search(row)
    if tool == "search":
        words = _MATCHED.search(row)
        return f"{who} matches a search for {subject!r}" + (f"; it contains the words {words['words'].strip()}" if words else "") + "."
    if section == "definition":
        return f"{who} is where {s} is defined."
    if section == "callers":
        method = re.search(r", calls (`.+)$", row)  # of a class one of its methods
        return f"{who} calls {method[1] if method else s}."
    if section == "references":
        return f"{who} refers to {s} without a call."
    if section == "named":
        return f"{who} has the name {s}, and no link says what is meant."
    if section == "may-call":
        return f"{who} may call {s}, and nothing says what its value is."
    if section in ("uses", "used-by"):
        through = re.search(r", through (`[^`]+`)", row)
        said = f"{s} uses {who}" if section == "uses" else f"{who} uses {s}"
        return said + (f", through {through[1]}" if through else "") + "."
    if section == "callees":
        if tool == "impact" or depth:
            return f"{s} reaches {who} through its calls" + (f", {depth[1]} call(s) away" if depth else "") + "."
        return f"{who} is called by {s}."
    if section == "subclasses":
        return f"{who} is a subclass of {s}."
    if section == "parents":
        return f"{who} is a parent class of {s}."
    if section == "used-as-type":
        return f"{who} uses {s} as a type."
    if section == "dependents":
        hops = _HOPS.search(row)
        direct = "direct caller" if "calls it directly" in row else "uses it directly" if "uses it directly" in row else ""
        how = hops[1] if hops else (f"{depth[1]} step(s) away" if depth else direct)
        tier = next((t for t in ("will break", "likely affected", "may need testing") if t in row), "")
        text = f"{who} depends on {s}" + (f" ({how})" if how else "")
        return text + (f"; a change to {s} {'' if tier == 'will break' else 'is '}{tier} it." if tier else ".").replace(
            "is likely affected it", "likely affects it"
        ).replace("is may need testing it", "may need it tested")
    if section == "tests":
        return f"{who} holds tests that exercise {s}."
    if section == "changed":
        return f"{who} is defined in a file this change modifies."
    if section == "unmapped":
        return f"{who} is changed by this change."
    if section in ("will-break", "likely-affected", "may-need-testing"):
        return (
            f"{who} is reached from the changed code" + (f", {depth[1]} step(s) away" if depth else "") + f" ({section.replace('-', ' ')})."
        )
    return f"{who} is named in connection with {s}."


def _named(line: str, start: int) -> tuple[str, str]:
    """(name, kind) of the row a place sits in: the words before the place, and a ``(Kind)`` right after it."""
    before = _NUMBERED.sub("", line[:start]).strip().strip("`-:").strip()
    name = before.split()[-1].strip("`") if before else ""
    kind = re.match(r"\s*\((?P<k>[A-Z]\w+)\)", line[line.find("]", start) + 1 :] if "]" in line[start:] else "")
    return name, kind["k"] if kind else ""


def _relay_name(node_id: str) -> tuple[str, str]:
    """(qualified name, kind) of a graph node id ``path:Qual.name:Kind``."""
    _path, _, rest = node_id.partition(":")
    qual, _, kind = rest.rpartition(":")
    return (qual, kind) if qual else (node_id, "")


def reply_places(call: Call) -> list[Place]:
    """Every place one reply names, with the facts it states about each, in the order the reply shows them."""
    tool = ALIASES.get(call.tool, call.tool)
    asked = call.args.get("symbol") or call.args.get("query") or call.args.get("pattern") or call.args.get("file_path") or ""
    subject = "" if isinstance(asked, list) else str(asked)  # of a list each name stands above its own answer
    section = "results" if tool == "search" else ("changed" if tool == "detect_changes" else "other")
    out: list[Place] = []
    ranks: Counter[str] = Counter()
    file_head: str | None = None
    fenced = False

    def add(path: str, line: int | None, end: int | None, who: str, row: str, sec: str | None = None) -> None:
        sec = sec or section
        if sec == "next-steps":
            return
        ranks[sec] += 1
        out.append(Place(path, line, end, _fact(tool, sec, subject, who, row), sec, ranks[sec]))

    for n, raw in enumerate(call.text.splitlines()):
        if isinstance(asked, list) and raw.startswith("=== "):
            subject, section = raw.removeprefix("=== "), "other"
            continue
        line = raw.rstrip()
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if fenced or not line.strip() or line.lstrip().startswith("|") or line.lstrip().startswith("..."):
            continue
        if line.startswith("#"):
            section, file_head = _section(tool, line), None
            m = _BRACKET.search(line) or _PAREN.search(line)
            if m:  # a heading that names the symbol asked about: its own place
                add(m["path"], int(m["line"]), _end(m), _who(subject, "", m["path"], int(m["line"])), line, "definition")
            continue
        if tool == "callers":
            heading = _USES.match(line)
            if heading:
                section = "named" if heading["named"] else "references"
                continue
            line = line.partition(" | ")[0] if section != "callers" and not _CODE_LINE.match(line) else line
        if tool in ("context", "callers") and _CODE_LINE.match(line):  # of the symbol, or of the user above it
            continue
        if _STANDS_IN.search(line):
            section = "named"
            continue
        label = _RELAY_LABEL.match(line.strip())
        if label:
            section = _section(tool, label["label"])
            continue
        if line.startswith("Tests to run"):
            for path in re.findall(_FILE, line.partition(":")[2]):
                add(path, None, None, path, line, "tests")
            continue
        if tool == "context" and line.startswith("**Kind:**"):
            m = _BARE.search(line)
            if m:
                kind = re.search(r"\*\*Kind:\*\*\s*(\w+)", line)
                add(
                    m["path"],
                    int(m["line"]),
                    _end(m),
                    _who(subject, kind[1] if kind else "", m["path"], int(m["line"])),
                    line,
                    "definition",
                )
            continue
        relay = _RELAY_ROW.match(line)
        if relay and ":" in relay["id"]:
            name, kind = _relay_name(relay["id"])
            at = int(relay["line"]) if relay["line"] else None
            tail = relay["tail"].lower()
            if not relay["how"] and (
                n == 0 or tail.startswith(":")
            ):  # the subject's own line: first, or "<subject>: N callers" and the like
                if "callers" in tail:
                    section = "callers"
                elif "dependents" in tail:
                    section = "dependents"
                elif "calls " in tail:
                    section = "callees"
                if tool in ("context", "callers", "impact"):
                    add(relay["path"], at, None, _who(name, kind, relay["path"], at), line, "definition")
                    continue
            row = line if not relay["depth"] else f"depth {relay['depth']} {line}"
            who = _who(name, kind, relay["path"], at) + (" (a test)" if relay["test"] else "")
            own = relay["how"].replace(" ", "-") if relay["how"] else None
            if tool == "callers" and section == "callers":
                own = "may-call" if tail.startswith(" may call it") else "references" if _NO_CALL.match(tail) else None
            add(relay["path"], at, None, who, row, own)
            continue
        alone = _FILE_ALONE.match(line)
        if alone and ":" not in line:
            if section in ("unmapped", "tests"):
                add(alone["path"], None, None, alone["path"], line)
            else:
                file_head = alone["path"]
            continue
        ticked = _TICKED.match(line)
        if ticked and file_head:
            add(file_head, int(ticked["line"]), None, _who(ticked["name"], "", file_head, int(ticked["line"])), line)
            continue
        taken: list[tuple[int, int]] = []
        for rx in (_BRACKET, _PAREN, _BARE):
            for m in rx.finditer(line):
                if any(a <= m.start() < b for a, b in taken):
                    continue
                taken.append((m.start(), m.end()))
                name, kind = _named(line, m.start())
                tick = re.search(r"`([^`]+)`", line[: m.start()])
                name = tick[1] if tick and not name else name
                add(m["path"], int(m["line"]), _end(m), _who(name, kind, m["path"], int(m["line"])), line)
    return out


def _end(m: re.Match[str]) -> int | None:
    return int(m["end"]) if m["end"] else None


# -- rows, as review_places writes them ---------------------------------------------------------------------------------


def rows_of(case: str, draws: list[tuple[Any, list[Call]]]) -> tuple[list[J], Counter[str], Counter[str]]:
    """One case's places over all its draws' calls, deduped per (path, line, text, side), every occurrence kept; and
    the replies per tool (the denominator of its strata) and the calls left out (failed, or counted only)."""
    merged: dict[tuple[str, Any, str, str], J] = {}
    replies: Counter[str] = Counter()
    skipped: Counter[str] = Counter()
    for draw, run in draws:
        for k, call in enumerate(run, 1):
            tool = ALIASES.get(call.tool, call.tool)
            if call.kind != "mcp" or not call.ok or tool in COUNTED_ONLY:
                why = "a CLI run" if call.kind != "mcp" else ("failed" if not call.ok else "counted only")
                skipped[f"{tool}:{why}"] += 1
                continue
            replies[tool] += 1
            for p in reply_places(call):
                stratum = f"mcp/{tool}:{p.section}"
                row = merged.setdefault(
                    (p.path, p.line, p.text, "RIGHT"),
                    {
                        "item": {"case": case, "path": p.path, "line": p.line, "side": "RIGHT", "text": p.text},
                        "key": {"strata": [], "rules": [], "span": [p.line, p.end] if p.end and p.line else None, "occurrences": []},
                    },
                )
                row["key"]["strata"] = sorted({*row["key"]["strata"], stratum})
                row["key"]["occurrences"].append(
                    {
                        "generator": "mcp",
                        "check": tool,
                        "section": p.section,
                        "stratum": stratum,
                        "pr": case,
                        "draw": draw,
                        "call": k,
                        "rank": p.rank,
                        "source": "mcp",
                    }
                )
    return list(merged.values()), replies, skipped


def strata_summary(rows: list[J], replies: Counter[str], cases: set[str], gold: dict[str, list[str]]) -> J:
    """review_places' STRATA.json for MCP places: per stratum, the median places per reply of its tool (a reply that
    shows none counts 0), duplicates per reply (an occurrence beyond the first of one place in one reply), and
    bug_file [cases where a place in it sits in a gold file, cases with gold]."""
    per: dict[str, list[Any]] = defaultdict(lambda: [Counter(), 0, set()])
    for row in rows:
        item = row["item"]
        for s in row["key"]["strata"]:
            in_reply = Counter((str(o.get("draw")), o.get("call")) for o in row["key"]["occurrences"] if o["stratum"] == s)
            for reply in in_reply:
                per[s][0][(item["case"], *reply)] += 1
            per[s][1] += sum(in_reply.values()) - len(in_reply)
            if item["path"] in set(gold.get(item["case"], [])):
                per[s][2].add(item["case"])
    with_gold = sum(1 for c in cases if gold.get(c))
    out: J = {}
    for s, (counts, dups, bug_cases) in sorted(per.items()):
        n = replies[s.removeprefix("mcp/").partition(":")[0]]
        shown = [*counts.values(), *[0] * max(0, n - len(counts))]
        out[s] = {
            "places_per_reply_median": statistics.median(shown) if shown else 0,
            "duplicates_per_reply": round(dups / n, 3) if n else 0,
            "bug_file": [len(bug_cases), with_gold],
        }
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Every place code-intel's MCP replies showed a reviewing model, one row per place.")
    ap.add_argument("manifest", type=Path)
    ap.add_argument("out_dir", type=Path)
    ap.add_argument("--gold", type=Path, default=None, help="{case: [gold paths]}, for STRATA.json's bug_file")
    args = ap.parse_args(argv)
    by_case: dict[str, list[tuple[Any, list[Call]]]] = defaultdict(list)
    for entry in _decoded(args.manifest.read_text().splitlines()):
        if isinstance(entry, dict) and entry.get("case") is not None:
            by_case[str(entry["case"])].extend(runs_of(entry))
    rows: list[J] = []
    replies: Counter[str] = Counter()
    skipped: Counter[str] = Counter()
    for case, draws in sorted(by_case.items()):
        case_rows, case_replies, case_skipped = rows_of(case, draws)
        rows += case_rows
        replies.update(case_replies)
        skipped.update(case_skipped)
    gold = json.loads(args.gold.read_text()) if args.gold else {}
    args.out_dir.mkdir(parents=True, exist_ok=True)
    _write(args.out_dir / "places.jsonl", "".join(json.dumps(r) + "\n" for r in rows))
    _write(args.out_dir / "STRATA.json", json.dumps(strata_summary(rows, replies, set(by_case), gold), indent=1) + "\n")
    _write(
        args.out_dir / "CALLS.json",
        json.dumps({"replies": dict(sorted(replies.items())), "left_out": dict(sorted(skipped.items()))}, indent=1) + "\n",
    )
    print(f"mcp places: cases {len(by_case)}, replies {sum(replies.values())}, places {len(rows)}, left out {sum(skipped.values())}")
    return 0


def _write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


if __name__ == "__main__":
    raise SystemExit(main())
