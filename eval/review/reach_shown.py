"""Where a missed bug sat in what ``code-intel review`` put in front of the model: model-free, from the review's JSON.

A model run of ``code-intel review`` shows the model three things of code-intel's: the diff (``git diff -U3 -M``; whole
with ``--prompt-file``), the evidence block (the report's ``facts``) and the reach text (:mod:`code_intel.review.reach`:
callers one hop up and callees two down, in ``--reach-order``, the longest run of symbol blocks that fits
``--reach-tokens``). For a missed bug the first question is whether its lines were in any of them. Two steps, so the
gold never leaves the place that holds it:

``manifest``: what code-intel showed for one change and arm, with no gold in it (spans only, no code)::

    python -m eval.review.reach_shown manifest --arm d1.json [--arm d2.json ...] --full full.json \\
        --diff change.diff [--budget 8000] --out manifest.json

- ``--arm``: a draw's JSON (``--format json`` or ``--out``). Run the arm with ``--reach`` so its JSON keeps the reach
  text: in a model run ``--reach`` changes nothing the model gets, it only records the text. Draws of one change get
  the same text (``draws_agree``).
- ``--full``: a model-free run of the same change at the same pin and order with a budget every reached symbol fits,
  ``code-intel review <range> --no-model --reach --reach-order <the arm's> --reach-tokens 10000000 --format json``.
  Its blocks are every symbol the walk reached, in the arm's order, and the arm's blocks are their first N: the reach
  text stops at the first block that does not fit. ``replay_ok`` checks that with the product's own budget (an arm
  with ``--reach-sections`` spends the budget on its sections first, so it fails there). Without the arm's reach text
  the blocks it got are replayed from the full run (``replay_ok`` null).
- ``--diff``: ``git diff --no-color --no-ext-diff -U3 -M <base> <head>``, the diff the model read.

``where``: for each gold item (``path`` and head-side ``start``/``end``, or ``line``; or ``gold: [kind, path, start,
end]``), the first place it was, in this order::

    python -m eval.review.reach_shown where --manifest manifest.json --gold gold.jsonl --out where.jsonl

- ``diff``: a hunk shows one of its lines (context lines included);
- ``fact``: a fact of the report names one of its lines (the evidence block shows at most 40 facts within its
  character budget: with more facts (``facts``), check that this one was shown);
- ``reach``: a reach block the model got shows one of its lines;
- ``cut-in-symbol``: a shown block's symbol holds it, past the lines the block shows (about 1,000 tokens a symbol);
- ``reached``: the walk reached a symbol holding it, but the budget ran out first (``needs_tokens``: the
  ``--reach-tokens`` that would have shown it, in this order);
- ``absent``: none of code-intel's context held it (further than the walk goes, a test, or not code).

A missing input file stops either step with one line, the flag and path it could not find (a relative path is read
from the working directory, which the line names), and exit code 2. ``--out``'s folder is made when it does not exist.

The first three put the lines in front of the model (a miss there is the model's: shown and not seen, or read and
judged safe); the last three are where code-intel lost it.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from code_intel.advanced.budget import Budget

FORMAT = "code-intel.reach-shown/1"
PLACES = ("diff", "fact", "reach", "cut-in-symbol", "reached")
_HEADING = re.compile(r"^#### hop (\d+), (callee|caller) of `(.*?)`: `(.*?)` \(([^()]*)\) at (.+):(\d+)-(\d+)$")
_MORE = re.compile(r"^ +… \d+ more lines, to (.+):(\d+)$")
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_STARTS = re.compile(r"^#### hop ", re.M)


def split_blocks(reach: str) -> list[str]:
    """The reach text's symbol blocks, each exactly as the budget took it (the text joins them with one newline)."""
    starts = [m.start() for m in _STARTS.finditer(reach)]
    ends = [s - 1 for s in starts[1:]] + [len(reach)]
    return [reach[a:b] for a, b in zip(starts, ends)]  # no heading (nothing reached or nothing fit): no block


def parse_block(block: str) -> dict[str, Any]:
    """A block's heading as fields: the symbol, how it was reached, and its lines: ``start``-``shown_to`` shown, to
    ``end`` (the symbol's last line, past the cut when the block says how many more lines it has)."""
    lines = block.rstrip("\n").split("\n")
    m = _HEADING.match(lines[0])
    if m is None:
        raise ValueError(f"not a reach block heading: {lines[0][:120]!r}")
    more = _MORE.match(lines[-1])
    return {
        "symbol": m[4],
        "kind": m[5],
        "hop": int(m[1]),
        "direction": m[2],
        "via": m[3],
        "path": m[6],
        "start": int(m[7]),
        "shown_to": int(m[8]),
        "end": int(more[2]) if more else int(m[8]),
    }


def shown_count(blocks: Sequence[str], tokens: int) -> int:
    """How many of *blocks* a reach text of *tokens* holds: the product's budget takes them in order and stops at the
    first that does not fit."""
    budget = Budget(tokens)
    return next((i for i, block in enumerate(blocks) if not budget.add(block)), len(blocks))


def needs_tokens(blocks: Sequence[str]) -> list[int]:
    """For each block, the smallest ``--reach-tokens`` whose reach text holds it (it grows along the order)."""
    out: list[int] = []
    low = 1
    for i in range(len(blocks)):
        high = low
        while shown_count(blocks[: i + 1], high) <= i:
            high *= 2
        while low < high:
            mid = (low + high) // 2
            low, high = (low, mid) if shown_count(blocks[: i + 1], mid) > i else (mid + 1, high)
        out.append(low)
    return out


def diff_spans(diff: str) -> list[dict[str, Any]]:
    """The head-side lines each hunk of a unified diff shows, context lines included."""
    out: list[dict[str, Any]] = []
    path: str | None = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = None if line[4:] == "/dev/null" else line[4:].removeprefix("b/")
            continue
        m = _HUNK.match(line)
        count = int(m[2]) if m and m[2] is not None else 1
        if m and path and count:
            out.append({"path": path, "start": int(m[1]), "end": int(m[1]) + count - 1})
    return out


def _facts(arm: dict[str, Any]) -> list[dict[str, Any]]:
    return [{k: f.get(k) for k in ("id", "kind", "path", "line")} for f in arm.get("facts") or [] if f.get("path")]


def _same(arms: Sequence[dict[str, Any]]) -> bool:
    """Whether every draw got the same reach text and facts (code-intel's part of a prompt does not depend on the draw)."""
    keys = {json.dumps([arm.get("reach"), _facts(arm)], sort_keys=True) for arm in arms}
    return len(keys) == 1


def _blocks(arm: dict[str, Any], full: dict[str, Any] | None, budget: int) -> tuple[list[dict[str, Any]], bool | None]:
    """Every listed block with whether the model got it and what budget would show it, and whether the full run's
    first blocks at *budget* are exactly the arm's (None without a full run or without the arm's reach text)."""
    shown = split_blocks(arm.get("reach") or "")
    if full is None:
        return [parse_block(b) | {"shown": True, "needs_tokens": None} for b in shown], None
    listed = split_blocks(full.get("reach") or "")
    replay_ok = None if arm.get("reach") is None else listed[: shown_count(listed, budget)] == shown
    n = len(shown) if arm.get("reach") is not None else shown_count(listed, budget)
    needs = needs_tokens(listed)
    return [parse_block(b) | {"shown": i < n, "needs_tokens": needs[i]} for i, b in enumerate(listed)], replay_ok


def manifest(arms: Sequence[dict[str, Any]], full: dict[str, Any] | None, diff: str | None, budget: int) -> dict[str, Any]:
    """What code-intel showed the model for one change and arm: diff hunks, facts and reach blocks, as spans."""
    if not arms:
        raise ValueError("manifest needs at least one --arm")
    first = arms[0]
    blocks, replay_ok = _blocks(first, full, budget)
    for rank, block in enumerate(blocks, 1):
        block["rank"] = rank
    order = (first.get("stats") or {}).get("reach_order")
    return {
        "format": FORMAT,
        "order": "facts" if order else "nearest",
        "budget": budget,
        "draws": len(arms),
        "draws_agree": _same(arms),
        "reach_recorded": first.get("reach") is not None,
        "replay_ok": replay_ok,
        "listed": len(blocks),
        "shown": sum(b["shown"] for b in blocks),
        "reach_order": order,
        "diff": diff_spans(diff) if diff is not None else None,
        "facts": _facts(first),
        "blocks": blocks,
    }


def gold_span(item: dict[str, Any]) -> tuple[str, int, int]:
    """``(path, start, end)`` of a gold item: ``path`` with ``start``/``end`` or ``line``, or ``gold: [kind, path,
    start, end]``."""
    if isinstance(item.get("gold"), list) and len(item["gold"]) == 4:
        _kind, path, start, end = item["gold"]
        return str(path), int(start), int(end)
    start = item.get("start", item.get("line"))
    if not item.get("path") or start is None:
        raise ValueError(f"a gold item needs path and start/end or line: {sorted(item)}")
    return str(item["path"]), int(start), int(item.get("end") or start)


def _meets(path: str, a: int, b: int, span_path: str, x: int, y: int) -> bool:
    return path == span_path and x <= b and a <= y


def _lines(blk: dict[str, Any], part: str) -> tuple[int, int]:
    """A block's lines: ``shown`` (what the text holds), ``past`` (its symbol's lines past the cut) or ``all``."""
    return {
        "shown": (blk["start"], blk["shown_to"]),
        "past": (blk["shown_to"] + 1, blk["end"]),
        "all": (blk["start"], blk["end"]),
    }[part]


def _first(blocks: Iterable[dict[str, Any]], shown: bool, part: str, span: tuple[str, int, int]) -> dict[str, Any] | None:
    """The first block, given to the model or not (*shown*), whose lines of *part* meet *span*: its rank, symbol, how
    it was reached and the budget that shows it."""
    path, a, b = span
    for blk in blocks:
        if blk["shown"] is shown and _meets(path, a, b, blk["path"], *_lines(blk, part)):
            return {k: blk[k] for k in ("rank", "symbol", "hop", "direction", "needs_tokens")}
    return None


def _hits(man: dict[str, Any], span: tuple[str, int, int]) -> dict[str, Any]:
    """Each place that held *span*: whether a diff hunk did, the facts' ids, or the first block of each kind."""
    path, a, b = span
    blocks = man["blocks"]
    return {
        "diff": any(_meets(path, a, b, d["path"], d["start"], d["end"]) for d in man["diff"] or []),
        "fact": [f["id"] for f in man["facts"] if f["path"] == path and f["line"] is not None and a <= f["line"] <= b],
        "reach": _first(blocks, True, "shown", span),
        "cut-in-symbol": _first(blocks, True, "past", span),
        "reached": _first(blocks, False, "all", span),
    }


def where(man: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    """The gold *item* with ``where`` (the first of :data:`PLACES` that held it, else ``absent``), what each place
    held, and whether its file was in the diff or the reach at all."""
    span = gold_span(item)
    hits = _hits(man, span)
    place = next((p for p in PLACES if hits[p]), "absent")
    files = {d["path"] for d in man["diff"] or []} | {blk["path"] for blk in man["blocks"]}
    return item | {"where": place, "places": hits, "file_in_context": span[0] in files}


def _read_json(path: str) -> dict[str, Any]:
    return json.loads(Path(path).read_text())


def _write(path: str, text: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text)


def _missing(args: argparse.Namespace) -> str | None:
    """The first input file of the step that does not exist, as ``--flag: path``; None when all do."""
    flags = ("arm", "full", "diff") if args.step == "manifest" else ("manifest", "gold")
    for flag in flags:
        value = getattr(args, flag)
        for path in value if isinstance(value, list) else [value]:
            if path is not None and not Path(path).is_file():
                return f"--{flag}: {path}"
    return None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval.review.reach_shown",
        description="Where a missed bug sat in what code-intel review put in front of the model, model-free.",
    )
    sub = parser.add_subparsers(dest="step", required=True)
    m = sub.add_parser("manifest", help="what code-intel showed, per change and arm (no gold)")
    m.add_argument("--arm", action="append", required=True, help="a draw's review JSON (repeat for each draw)")
    m.add_argument("--full", help="the model-free run with every reached symbol (--reach-tokens 10000000)")
    m.add_argument("--diff", help="git diff --no-color --no-ext-diff -U3 -M <base> <head>")
    m.add_argument("--budget", type=int, default=8_000, help="the arm's --reach-tokens (default 8000)")
    m.add_argument("--out", required=True)
    w = sub.add_parser("where", help="where each gold item was in a manifest")
    w.add_argument("--manifest", required=True)
    w.add_argument("--gold", required=True, help="JSON lines, one gold item each")
    w.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    if missing := _missing(args):
        print(f"reach_shown {args.step}: no such file: {missing} (from {Path.cwd()})", file=sys.stderr)
        return 2
    if args.step == "manifest":
        full = _read_json(args.full) if args.full else None
        diff = Path(args.diff).read_text() if args.diff else None
        _write(args.out, json.dumps(manifest([_read_json(p) for p in args.arm], full, diff, args.budget), indent=1) + "\n")
        return 0
    man = _read_json(args.manifest)
    rows = [json.loads(line) for line in Path(args.gold).read_text().splitlines() if line.strip()]
    _write(args.out, "".join(json.dumps(where(man, row)) + "\n" for row in rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
