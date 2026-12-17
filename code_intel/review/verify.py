"""Check any reviewer's findings against the code graph: keep the ones it supports, drop the rest, each with a reason.

A model or a review bot writes findings with confidence, but some of them cannot be true: the file or line does not
exist, the line is nowhere near the change, a named function does not exist, or a claimed caller never calls the
changed code. ``code-intel review RANGE --verify FINDINGS.json`` keeps a finding only when all of these hold:

1. Its file and line exist on one side of the change.
2. Its line is in the change, within ``NEAR_LINES`` of it, inside a changed symbol, or in code the change reaches. Code
   the change reaches is a caller one hop up or a callee two hops down (:mod:`code_intel.review.reach`). The line may
   also be a site the graph's own checks cited, or in a test that names a changed symbol. A finding with a file but no
   line is kept when its file is in the change.
3. Every code name it puts in backticks exists: as a symbol at either side, or as a word in the files the change
   touches or the file it cites. Keywords, builtins and literals such as ``None`` are not checked.
4. Every caller it claims ("called from `x`", "`x` calls it") calls, or at least names, a changed symbol.

The input is a JSON list of findings, or an object holding one under ``findings``, ``comments``, ``issues`` or
``results``. Keys are read loosely (``path`` or ``file``, ``line`` or ``start_line``, ``title`` or ``body`` ...), so
any reviewer's output fits. Each finding comes back unchanged, with a ``verify`` record: ``kept`` and ``reason``.
"""

from __future__ import annotations

import builtins
import json
import keyword
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_intel.review.checks import REF_EDGES, Context, Index, is_test_path, qual_of, span
from code_intel.review.model import Report
from code_intel.review.reach import CALLEE_HOPS, CALLER_HOPS, changed_symbols, walk

SCHEMA = "code-intel.verify/1"
NEAR_LINES = 3  # a model often cites the line before or after the one it means
_LISTS = ("findings", "comments", "issues", "results")
_KEYS = {
    "path": ("path", "file", "filename", "file_path"),
    "line": ("line", "start_line", "line_start", "startLine", "original_line"),
    "text": ("title", "summary", "claim", "message", "body", "description", "comment"),
    "symbol": ("symbol", "function"),
}
_TICKED = re.compile(r"`([^`\n]{1,120})`")
_NAME = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*")
_WORD = re.compile(r"[A-Za-z_$][\w$]*")
_CALLER = re.compile(
    r"(?:called (?:by|from|in)|callers? (?:such as |like |in )?)\s*`([^`]+)`|`([^`]+)`\s+(?:still )?(?:calls|invokes)",
    re.IGNORECASE,
)
_REACH = f"callers {CALLER_HOPS} hop up, callees {CALLEE_HOPS} down"
_UNCHECKED = frozenset(keyword.kwlist) | frozenset(dir(builtins)) | {"null", "undefined", "this", "nil", "true", "false"}


@dataclass(frozen=True)
class Claim:
    """What a finding says, whatever its reviewer called the fields."""

    path: str
    line: int | None
    text: str
    symbol: str


def load_findings(text: str) -> list[dict[str, Any]]:
    """The findings in a reviewer's JSON output: a list, or the first list under one of ``_LISTS``."""
    data = json.loads(text)
    if isinstance(data, dict):
        data = next((data[k] for k in _LISTS if isinstance(data.get(k), list)), [])
    return [f for f in data if isinstance(f, dict)] if isinstance(data, list) else []


def claim_of(raw: dict[str, Any], repo: Path | None = None) -> Claim:
    def first(key: str) -> Any:
        return next((raw[k] for k in _KEYS[key] if raw.get(k) not in (None, "")), None)

    path = str(first("path") or "").strip()
    if repo is not None and path.startswith(str(repo)):
        path = path[len(str(repo)) :]
    path = path.removeprefix("./").removeprefix("a/").removeprefix("b/").lstrip("/")
    m = re.search(r"\d+", str(first("line") or ""))
    text = " ".join(str(raw[k]) for k in _KEYS["text"] if raw.get(k))
    return Claim(path, int(m.group()) if m else None, text, str(first("symbol") or ""))


def verify_findings(raws: list[dict[str, Any]], report: Report, repo: Path | None = None) -> dict[str, Any]:
    """Each finding checked against *report*'s graph context, split into kept and dropped."""
    if report.context is None:
        raise ValueError("the review has no graph context to verify against")
    check = Verifier(report.context, report)
    rows = [raw | {"verify": check(claim_of(raw, repo))} for raw in raws]
    kept = [r for r in rows if r["verify"]["kept"]]
    return {
        "schema": SCHEMA,
        "base": report.base_sha,
        "head": report.head_sha,
        "counts": {"findings": len(rows), "kept": len(kept), "dropped": len(rows) - len(kept)},
        "kept": kept,
        "dropped": [r for r in rows if not r["verify"]["kept"]],
    }


class Verifier:
    """The checks of the module docstring, over one review's context; call it with a claim for its verdict."""

    def __init__(self, ctx: Context, report: Report) -> None:
        self.ctx = ctx
        self.cited = {(e.path, e.line) for f in report.findings for e in f.evidence if e.line}
        self.changed = ctx.added_ids | ctx.modified_ids | ctx.removed_ids | set(ctx.renamed) | set(ctx.moved)
        self.changed |= set(ctx.renamed.values()) | set(ctx.moved.values())
        self.changed_names = {qual_of(i).split(".")[-1] for i in self.changed}
        self.reached = walk(ctx.hix, changed_symbols(ctx))
        self.known = set(ctx.hix.by_name) | set(ctx.bix.by_name)
        for path in ctx.diff.changed_paths():
            self.known |= self._words(path)

    def __call__(self, c: Claim) -> dict[str, Any]:
        """``{kept, reason}``: the first check that fails, or else where the finding sits."""
        reasons = []
        for check in (self._place, self._names, self._callers):
            kept, why = check(c)
            if not kept:
                return {"kept": False, "reason": why}
            reasons.append(why)
        return {"kept": True, "reason": reasons[0]}

    # -- 1 and 2: the place ----------------------------------------------------------------------------------------

    def _place(self, c: Claim) -> tuple[bool, str]:
        if c.line is None:
            if c.path in self.ctx.diff.changed_paths():
                return True, "a file in the change"
            return False, f"no line, and {c.path or 'its file'} is not in the change"
        side, missing = self._side(c.path, c.line)
        if missing:
            return False, missing
        why = self._near_change(c.path, c.line, side) or self._in_symbol(c.path, c.line, side) or self._cited_or_test(c)
        if why:
            return True, why
        return False, f"line {c.line} of {c.path} is not in the change, near it, or in code it reaches ({_REACH})"

    def _side(self, path: str, line: int) -> tuple[str, str]:
        """("RIGHT" or "LEFT", "") for the side that has *line*, or ("", why neither has it)."""
        head, base = self.ctx.head.lines(path), self.ctx.base.lines(path)
        if not head and not base:
            return "", f"no file {path} at either side"
        if 1 <= line <= len(head):
            return "RIGHT", ""
        return ("LEFT", "") if 1 <= line <= len(base) else ("", f"{path} has no line {line} at either side")

    def _near_change(self, path: str, line: int, side: str) -> str:
        lines = (self.ctx.added_by_file if side == "RIGHT" else self.ctx.removed_by_file).get(path, set())
        gap = min((abs(line - ln) for ln in lines), default=NEAR_LINES + 1)
        if gap == 0:
            return "on a changed line"
        return f"{gap} line(s) from a changed line" if gap <= NEAR_LINES else ""

    def _in_symbol(self, path: str, line: int, side: str) -> str:
        """Inside a changed symbol (either side), or inside one the change reaches (head side)."""
        ix = self.ctx.hix if side == "RIGHT" else self.ctx.bix
        owners = {n.id for n in ix.by_file.get(path, []) if span(n)[0] <= line <= span(n)[1]}
        changed = sorted(owners & self.changed)
        if changed:
            return f"inside changed `{qual_of(changed[0])}`"
        hit = next((r for r in self.reached if r.sid in owners), None) if side == "RIGHT" else None
        return f"in `{qual_of(hit.sid)}`, a {hit.direction} of the change ({hit.hop} hop)" if hit else ""

    def _cited_or_test(self, c: Claim) -> str:
        if (c.path, c.line) in self.cited:
            return "on a site the graph's checks cited"
        named = sorted(self.changed_names & self._words(c.path)) if is_test_path(c.path) else []
        return f"in a test that names changed `{named[0]}`" if named else ""

    # -- 3: the names ----------------------------------------------------------------------------------------------

    def _names(self, c: Claim) -> tuple[bool, str]:
        known = self.known | self._words(c.path)
        missing = [n for n in _ticked_names(f"{c.text} `{c.symbol}`") if n not in known]
        if missing:
            return False, f"names `{missing[0]}`, which is not in the code at either side"
        return True, ""

    # -- 4: the callers --------------------------------------------------------------------------------------------

    def _callers(self, c: Claim) -> tuple[bool, str]:
        for name in {_last(a or b) for a, b in _CALLER.findall(c.text)}:
            nodes = [*self.ctx.hix.by_name.get(name, []), *self.ctx.bix.by_name.get(name, [])]
            if nodes and not any(self._reaches_change(n.id, ix) for n in nodes for ix in (self.ctx.hix, self.ctx.bix)):
                return False, f"says `{name}` calls the changed code, but `{name}` neither calls nor names a changed symbol"
        return True, ""

    def _reaches_change(self, sid: str, ix: Index) -> bool:
        node = ix.symbols.get(sid)
        if node is None:
            return False
        if any(e.target_id in self.changed for e in ix.outgoing.get(sid, []) if e.type in REF_EDGES):
            return True
        a, b = span(node)
        snap = self.ctx.head if ix is self.ctx.hix else self.ctx.base
        return bool(self.changed_names & set(_WORD.findall("\n".join(snap.lines(node.file_path)[a - 1 : b]))))

    def _words(self, path: str) -> set[str]:
        return {w for snap in (self.ctx.head, self.ctx.base) for w in _WORD.findall("\n".join(snap.lines(path)))}


def _last(name: str) -> str:
    return name.strip().removesuffix("()").split(".")[-1]


def _ticked_names(text: str) -> list[str]:
    """The code names a finding puts in backticks, last part only (`Cart.total()` -> total), worth checking."""
    out = []
    for t in _TICKED.findall(text):
        t = t.strip().removesuffix("()")
        if _NAME.fullmatch(t) and len(name := _last(t)) >= 3 and name not in _UNCHECKED and name not in out:
            out.append(name)
    return out
