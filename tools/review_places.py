"""Every place code-intel showed a reviewing model, one row per place, for a blind noise audit of code-intel's answers.

A review's JSON (``code-intel review --format json``) holds the check findings with their evidence sites and the facts
about each changed symbol (callers, callees, tests, history); ``code-intel review-context --format json`` holds the
flags the model reads first, with their proof sites and code; the code outside the diff that a model's prompt shows
(the reach walk: a review JSON's ``reach`` text, from ``review --no-model --reach --format json`` at the same tree)
gives one place per symbol block; and the peers block (the same JSON's ``peers`` text, with ``--peers``) gives one
place per callee contract, other call site and field reader or writer. Each place becomes one row:

- ``item``: ``case``, ``path``, ``line``, ``side`` ("LEFT" for a base-side place) and ``text``: only what code-intel
  stated about that one place, in neutral words (no rule, tool or severity names: the audit's leak-marker scan);
- ``key``: ``strata`` (``check/<rule>``, ``review_context/<kind>``, ``evidence/<fact kind>``, ``reach/<caller |
  callee>``, ``peers/<contract | sibling | field>``), ``rules`` (for the
  leak scan), ``span`` and ``occurrences`` (``generator``/``check``/``section``, ``draw``, ``rank`` in its list,
  ``source``).

Rows are deduped per (case, path, line, text), keeping every occurrence. The model's own output (``issues``,
``design``) is not code-intel's answer and is left out. Model-free; stdlib only.

usage: python tools/review_places.py MANIFEST.jsonl OUT_DIR [--gold GOLD.json]
  MANIFEST: one reply per line: {"case": "c001", "review": "<review JSON>", "context": "<review-context JSON>"
            (optional), "reach": "<review JSON with a reach text, and a peers text with --peers>" (optional),
            "draw": <any> (optional)}
  GOLD:     {"c001": ["<gold path>", ...]} (optional), for STRATA.json's bug_file
  OUT_DIR:  places.jsonl and STRATA.json
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

J = dict[str, Any]

# The audit's own leak markers (noise_audit.LEAK_RE), plus the words a finding uses to grade itself.
_LEAK = re.compile(r"code[-_ ]?intel|\bseverity\b|\bconfidence\b|\bprecision\b|\b(error|warning|info|blocker|major|minor)\b\s*:", re.I)
_CLAUSE = re.compile(r"(?<=[.;])\s+")


def neutral(text: str, rules: Iterable[str]) -> str:
    """*text* without the clauses that name a rule, the tool or a grade."""
    names = [r for r in rules if r]
    keep = [c for c in _CLAUSE.split(" ".join(str(text or "").split())) if not _LEAK.search(c) and not any(n in c for n in names)]
    return " ".join(keep).strip()


def _place(path: Any, line: Any, side: Any, text: str, stratum: str, source: str, rank: int, rule: str = "", span: Any = None) -> J | None:
    if not path or not text:
        return None
    side = "LEFT" if str(side or "").upper() in ("LEFT", "OLD", "BASE") else "RIGHT"
    return {
        "path": str(path),
        "line": int(line) if line else None,
        "side": side,
        "text": text,
        "stratum": stratum,
        "source": source,
        "rank": rank,
        "rule": rule,
        "span": span,
    }


def review_places(review: J, rules: set[str]) -> Iterator[J]:
    """The check findings (where each is anchored, and each evidence site) and the facts of a review JSON."""
    for rank, f in enumerate(review.get("findings") or [], 1):
        yield from _finding_places(f, rank, rules)
    for rank, fact in enumerate(review.get("facts") or [], 1):
        text = neutral(str(fact.get("fact", "")), rules)
        yield from _some(
            _place(fact.get("path"), fact.get("line"), fact.get("side"), text, f"evidence/{fact.get('kind', '')}", "fact", rank)
        )


def _finding_places(f: J, rank: int, rules: set[str]) -> Iterator[J]:
    stratum, rule = f"check/{f.get('rule', '')}", str(f.get("rule", ""))
    said = neutral(f"{f.get('title', '')}. {f.get('message', '')}", rules)
    yield from _some(_place(f.get("path"), f.get("line"), f.get("side"), said, stratum, "finding", rank, rule))
    for e in f.get("evidence") or []:
        text = neutral("; ".join(x for x in (e.get("note"), e.get("fact")) if x), rules)
        yield from _some(_place(e.get("path"), e.get("line"), e.get("side"), text, stratum, "finding evidence", rank, rule))


def context_places(context: J, rules: set[str]) -> Iterator[J]:
    """The review-context flags: where each is anchored, its proof sites and the blocks of code it shows."""
    for i, flag in enumerate(context.get("flags") or [], 1):
        yield from _flag_places(flag, int(flag.get("rank") or i), rules)


def _flag_places(flag: J, rank: int, rules: set[str]) -> Iterator[J]:
    stratum, rule = f"review_context/{flag.get('kind', '')}", str(flag.get("rule", ""))
    yield from _some(
        _place(
            flag.get("path"), flag.get("line"), flag.get("side"), neutral(str(flag.get("title", "")), rules), stratum, "flag", rank, rule
        )
    )
    for p in flag.get("proof") or []:
        yield from _some(
            _place(p.get("path"), p.get("line"), p.get("side"), neutral(str(p.get("note", "")), rules), stratum, "flag proof", rank, rule)
        )
    for c in flag.get("context") or []:
        span = [c.get("line"), c.get("end_line") or c.get("line")]
        kind = f"review_context/{c.get('kind', '')}"
        yield from _some(
            _place(
                c.get("path"), c.get("line"), c.get("side"), neutral(str(c.get("why", "")), rules), kind, "flag context", rank, rule, span
            )
        )


def _some(place: J | None) -> Iterator[J]:
    if place is not None:
        yield place


# reach.py's block heading: "#### hop 1, caller of `total`: `price` (Function) at shop/pricing.py:4-5"
_HOP = re.compile(r"^#### hop (\d+), (caller|callee) of `([^`]*)`: `([^`]*)` \((\w+)\) at (\S+):(\d+)-(\d+)\s*$", re.M)


def reach_places(reach: str) -> Iterator[J]:
    """One place per symbol block of the reach walk, in the order shown."""
    for rank, m in enumerate(_HOP.finditer(reach or ""), 1):
        hop, direction, via, sym, kind, path, first, last = m.groups()
        text = f"`{sym}` ({kind}) is a {direction} of `{via}`, {hop} hop(s) from the change"
        yield from _some(_place(path, int(first), "RIGHT", text, f"reach/{direction}", "reach", rank, span=[int(first), int(last)]))


# The peers block's rows (code_intel.review.peers / data_sites): a callee's head and its contract rows, its other call
# sites ("also ..."), and each field site under the name it is listed for.
_CALLEE = re.compile(r"^- (\S+) \((\S+):(\d+)\), called at (.+):$")
_ROW = re.compile(r"^    (?!also )(\S.*)$")
_SIBLING = re.compile(r"^    also (\S+):(\d+) in (\S+) calls (\S+):  (.*)$")
_NAME = re.compile(r"^- `([^`]+)`, which the change (.+) \(`[^`]+`\); elsewhere:$")
_FIELD = re.compile(r"^  - (\S+):(\d+)(?: in (\S+))? (reads|writes|declares) (\S+):  (.*)$")


def peers_places(peers: str, rules: set[str]) -> Iterator[J]:
    """One place per callee contract (at the callee's def), per other call site of it and per field site, in the order
    shown; the "(N more ...)" and "too common" rows name no place."""
    callee: list[Any] = []  # [name, path, line, rows]
    name: tuple[str, str] = ("", "")
    rank = 0
    for line in (peers or "").splitlines():
        if m := _CALLEE.match(line):
            yield from _contract(callee, rules, rank)
            rank, callee = rank + 1, [m[1], m[2], int(m[3]), []]
        elif callee and (m := _ROW.match(line)):
            callee[3].append(m[1])
        elif m := _SIBLING.match(line):
            text = neutral(f"`{m[3]}` also calls `{m[4]}`: {m[5].strip()}", rules)
            yield from _some(_place(m[1], int(m[2]), "RIGHT", text, "peers/sibling", "peers", rank))
        elif m := _NAME.match(line):
            yield from _contract(callee, rules, rank)
            rank, callee, name = rank + 1, [], (m[1], m[2])
        elif m := _FIELD.match(line):
            where = f"`{m[3]}`" if m[3] else "module-level code"
            text = neutral(f"{where} {m[4]} `{m[5]}`, which the change {name[1]}: {m[6].strip()}", rules)
            yield from _some(_place(m[1], int(m[2]), "RIGHT", text, "peers/field", "peers", rank))
    yield from _contract(callee, rules, rank)


def _contract(callee: list[Any], rules: set[str], rank: int) -> Iterator[J]:
    """A callee's contract as one place at its def: what the block says it takes, raises and returns."""
    if callee:
        name, path, line, rows = callee
        yield from _some(
            _place(
                path,
                line,
                "RIGHT",
                neutral(f"`{name}`, which the change calls: " + " | ".join(rows), rules),
                "peers/contract",
                "peers",
                rank,
            )
        )


def _rules_of(review: J, context: J) -> set[str]:
    return {str(x.get("rule")) for x in [*(review.get("findings") or []), *(context.get("flags") or [])] if x.get("rule")}


def _occurrence(p: J, draw: Any) -> J:
    kind, _, name = p["stratum"].partition("/")
    dim = {"check": "check", "review_context": "generator", "evidence": "section", "reach": "section", "peers": "section"}.get(
        kind, "section"
    )
    return {dim: name, "stratum": p["stratum"], "draw": draw, "rank": p["rank"], "source": p["source"]}


def rows_of(case: str, replies: list[tuple[J, J, J, Any]]) -> list[J]:
    """One case's places over all its replies, deduped per (path, line, text), every occurrence kept."""
    merged: dict[tuple[str, Any, str, str], J] = {}
    for review, context, reach, draw in replies:
        rules = _rules_of(review, context)
        shown = str(reach.get("reach") or review.get("reach") or "")
        peers = str(reach.get("peers") or review.get("peers") or "")
        for p in [*review_places(review, rules), *context_places(context, rules), *reach_places(shown), *peers_places(peers, rules)]:
            k = (p["path"], p["line"], p["text"], p["side"])
            row = merged.setdefault(
                k,
                {
                    "item": {"case": case, "path": p["path"], "line": p["line"], "side": p["side"], "text": p["text"]},
                    "key": {"strata": [], "rules": [], "span": p["span"], "occurrences": []},
                },
            )
            key = row["key"]
            key["strata"] = sorted({*key["strata"], p["stratum"]})
            key["rules"] = sorted({*key["rules"], *rules})
            key["occurrences"].append(_occurrence(p, draw))
    return list(merged.values())


def strata_summary(rows: list[J], replies_per_case: dict[str, int], gold: dict[str, list[str]]) -> J:
    """Per stratum: the median places per reply (replies without one count as 0), the mean duplicates per reply (an
    occurrence beyond the first of one place in one reply), and bug_file [cases where a place sits in a gold file,
    cases with gold]."""
    n_replies = sum(replies_per_case.values())
    with_gold = sum(1 for c in replies_per_case if gold.get(c))
    out = {}
    for s, (counts, dups, bug_cases) in sorted(_tally(rows, gold).items()):
        counts += [0] * max(0, n_replies - len(counts))
        out[s] = {
            "places_per_reply_median": statistics.median(counts) if counts else 0,
            "duplicates_per_reply": round(dups / n_replies, 3) if n_replies else 0,
            "bug_file": [len(bug_cases), with_gold],
        }
    return out


def _tally(rows: list[J], gold: dict[str, list[str]]) -> dict[str, tuple[list[int], int, set[str]]]:
    """Per stratum: places per (case, draw) that has any, duplicate occurrences, and the cases with a place in gold."""
    per: dict[str, list[Any]] = defaultdict(lambda: [Counter(), 0, set()])
    for row in rows:
        item = row["item"]
        for s in row["key"]["strata"]:
            draws = Counter(str(o.get("draw")) for o in row["key"]["occurrences"] if o["stratum"] == s)
            for d in draws:
                per[s][0][(item["case"], d)] += 1
            per[s][1] += sum(draws.values()) - len(draws)
            if item["path"] in set(gold.get(item["case"], [])):
                per[s][2].add(item["case"])
    return {s: (list(v[0].values()), v[1], v[2]) for s, v in per.items()}


def _load(path: str | None) -> J:
    return json.loads(Path(path).read_text()) if path else {}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Every place code-intel showed a reviewing model, one row per place.")
    ap.add_argument("manifest", type=Path)
    ap.add_argument("out_dir", type=Path)
    ap.add_argument("--gold", type=Path, default=None, help="{case: [gold paths]}, for STRATA.json's bug_file")
    args = ap.parse_args(argv)
    by_case: dict[str, list[tuple[J, J, J, Any]]] = defaultdict(list)
    for line in args.manifest.read_text().splitlines():
        if line.strip():
            m = json.loads(line)
            by_case[str(m["case"])].append((_load(m["review"]), _load(m.get("context")), _load(m.get("reach")), m.get("draw")))
    rows = [row for case, replies in sorted(by_case.items()) for row in rows_of(case, replies)]
    gold = json.loads(args.gold.read_text()) if args.gold else {}
    args.out_dir.mkdir(parents=True, exist_ok=True)
    _write(args.out_dir / "places.jsonl", "".join(json.dumps(r) + "\n" for r in rows))
    summary = strata_summary(rows, {c: len(r) for c, r in by_case.items()}, gold)
    _write(args.out_dir / "STRATA.json", json.dumps(summary, indent=1) + "\n")


def _write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


if __name__ == "__main__":
    main()
