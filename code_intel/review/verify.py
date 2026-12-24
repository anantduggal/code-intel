"""Check any reviewer's findings against the code graph: keep the ones it supports, drop the rest, each with a reason.

A model or a review bot writes findings with confidence, but some of them cannot be true: the file or line does not
exist, the line is nowhere near the change, a named function does not exist, or a claimed caller never calls the
changed code. ``code-intel review RANGE --verify FINDINGS.json`` keeps a finding only when all of these hold:

1. Its file and line exist on one side of the change.
2. Its line is in the change, within ``NEAR_LINES`` of it, inside a changed symbol, or in code the change reaches. Code
   the change reaches is a caller one hop up or a callee two hops down (:mod:`code_intel.review.reach`). The line may
   also be a cited third-hop behavior, a graph check site, or in a test naming a changed symbol. A finding with a file but no
   line is kept when its file is in the change, or when the reach context's sections named its file ("this file should
   change too": a co-change partner, a test that reaches the change; :mod:`code_intel.review.context_sections`). With a
   line, only a test file the tests section named counts: the sections show a partner's name, not its code.
3. A name it places IN THE REPO exists: its own ``symbol`` field, or a dotted name that starts with one of the repo's
   top-level packages (``shop.cart.total``). A name only mentioned in its text is UNKNOWN, never missing: it may come
   from the standard library, a dependency or another language (``ServerResponse``, ``$var``), and a cut-off summary
   ends in a fragment (`undefi`). Only complete backtick spans are read.
4. Every caller it claims ("called from `x`", "`x` calls it") reaches a changed symbol within ``CLAIM_HOPS`` calls, or
   at least names one; the reason gives the path. A claimed caller the graph does not have is unknown, not false.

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
from code_intel.review.model import ISSUES_SCHEMA, Report
from code_intel.review.model import SCHEMA as REVIEW_SCHEMA
from code_intel.review.reach import CALLEE_HOPS, CALLER_HOPS, changed_symbols, walk
from code_intel.review.replies import plain_escapes

SCHEMA = "code-intel.verify/1"
NEAR_LINES = 3  # a model often cites the line before or after the one it means
_LISTS = ("findings", "comments", "issues", "results")
_KEYS = {
    "path": ("path", "file", "filename", "file_path"),
    "line": ("line", "start_line", "line_start", "startLine", "original_line"),
    "text": ("title", "summary", "claim", "message", "body", "description", "comment", "what"),
    "symbol": ("symbol", "function"),
}
_TICKED = re.compile(r"`([^`\n]{1,120})`")
_NAME = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*")
_WORD = re.compile(r"[A-Za-z_$][\w$]*")
#: how a place on deleted code begins: its issue is reported on the base side (a review comment's LEFT side)
BASE_SIDE = "on the base side"
_NOT_NAMES = frozenset({*keyword.kwlist, "self", "cls", "None", "True", "False", "return", "pass"})
_CALLER = re.compile(
    r"(?:called (?:by|from|in)|callers? (?:such as |like |in )?)\s*`([^`]+)`|`([^`]+)`\s+(?:still )?(?:calls|invokes)",
    re.IGNORECASE,
)
_REACH = f"callers {CALLER_HOPS} hop up, callees {CALLEE_HOPS} down"
CLAIM_HOPS = 3  # a claimed caller may reach the change through wrappers: `a` calls `b` calls the changed `c`
_UNCHECKED = frozenset(keyword.kwlist) | frozenset(dir(builtins)) | {"null", "undefined", "this", "nil", "true", "false"}


@dataclass(frozen=True)
class Claim:
    """What a finding says, whatever its reviewer called the fields."""

    path: str
    line: int | None
    text: str
    symbol: str


def load_findings(text: str) -> list[dict[str, Any]]:
    """Read the review's issues when present. Other reviewers retain their usual list precedence."""
    data = json.loads(plain_escapes(text))
    if isinstance(data, dict):
        issues = data.get("issues")
        if data.get("schema") in (ISSUES_SCHEMA, REVIEW_SCHEMA) and isinstance(issues, list) and issues:
            data = issues
        else:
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


def _third_hop_sites(report: Report) -> set[tuple[str, int]]:
    """Only the operation on a three-call path extends normal verifier reach."""
    sites = set()
    for fact in report.facts:
        route = fact.route
        if fact.kind == "callee" and route and len(route.calls) == 3 and route.behavior:
            sites.add((fact.path, route.behavior.line))
    return sites


class Verifier:
    """The checks of the module docstring, over one review's context; call it with a claim for its verdict."""

    def __init__(self, ctx: Context, report: Report) -> None:
        self.ctx = ctx
        self.cited = {(e.path, e.line) for f in report.findings for e in f.evidence if e.line}
        # files the reach context's sections named (co-change partners, the tests that reach the change): path -> section
        self.context_files: dict[str, str] = dict(report.stats.get("context_sections", {}).get("files", {}))
        self.callee_sites = _third_hop_sites(report)
        from code_intel.review.review_context import flag_spans, generator_flags  # a plug-in may import this module

        made = generator_flags(report)  # the review_context generators' flags (skills, text links): code-intel's too
        self.cited |= {(p["path"], p["line"]) for g in made for p in g.get("proof", []) if p.get("line")}
        self.flag_spans = flag_spans(made)
        self.changed = ctx.added_ids | ctx.modified_ids | ctx.removed_ids | set(ctx.renamed) | set(ctx.moved)
        self.changed |= set(ctx.renamed.values()) | set(ctx.moved.values())
        self.changed_names = {qual_of(i).split(".")[-1] for i in self.changed}
        self.reached = walk(ctx.hix, changed_symbols(ctx))
        self.callers = {r.sid: r for r in walk(ctx.hix, changed_symbols(ctx), CLAIM_HOPS, 0)}
        self.known = set(ctx.hix.by_name) | set(ctx.bix.by_name)
        for path in ctx.diff.changed_paths():
            self.known |= self._words(path)
        self.packages = {p.split("/")[0].removesuffix(".py") for ix in (ctx.hix, ctx.bix) for p in ix.by_file}

    def __call__(self, c: Claim) -> dict[str, Any]:
        """``{kept, reason}``: the first check that fails, or else where the finding sits."""
        reasons = []
        for check in (self._place, self._names, self._callers):
            kept, why = check(c)
            if not kept:
                return {"kept": False, "reason": why}
            reasons.append(why)
        out = {"kept": True, "reason": "; ".join(r for r in reasons if r)}
        if reasons and reasons[0].startswith(BASE_SIDE):
            out["side"] = "LEFT"
        return out

    # -- 1 and 2: the place ----------------------------------------------------------------------------------------

    def _place(self, c: Claim) -> tuple[bool, str]:
        if c.line is None:
            if c.path in self.ctx.diff.changed_paths():
                return True, "a file in the change"
            if c.path in self.context_files:
                return True, self._context_file(c.path)
            return False, f"no line, and {c.path or 'its file'} is not in the change"
        side, missing = self._side(c.path, c.line)
        if missing:
            return False, missing
        why = self._near_change(c.path, c.line, side) or self._in_symbol(c.path, c.line, side) or self._cited_or_test(c)
        if not why and side == "RIGHT":
            why = self._on_removed(c)  # the line is the BASE's number of code the change deleted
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

    def _on_removed(self, c: Claim) -> str:
        """A claim about code the change DELETED cites it by the base's line numbers, and the head's line of that number
        is other code. Placed when its line is on, or within ``NEAR_LINES`` of, a deleted block whose code it names an
        identifier of (the base side: the issue is reported with side LEFT). A head claim whose number only happens to
        be a deleted line's, and which names nothing deleted, stays unplaced."""
        removed = self.ctx.removed_by_file.get(c.path, set())
        if not removed or c.line is None:
            return ""
        line = c.line
        blocks = [b for b in _blocks(removed) if min(abs(ln - line) for ln in b) <= NEAR_LINES]
        words = {
            w for b in blocks for w in code_names([self.ctx.base.line(c.path, ln) for ln in b], python=self.ctx.base.is_python(c.path))
        }
        named = sorted(w for w in words if re.search(rf"(?<![\w$]){re.escape(w)}(?![\w$])", c.text))
        if not named:
            return ""
        gap = min(abs(ln - line) for b in blocks for ln in b)
        where = f"line {line} of the base, which the change removed" if gap == 0 else f"{gap} line(s) from base lines the change removed"
        return f"{BASE_SIDE}: {where}, naming `{named[0]}`"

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
        if (c.path, c.line) in self.callee_sites:
            return "on the cited behavior of a callee of the change (3 hop)"
        if (c.path, c.line) in self.cited:
            return "on a site the graph's checks cited"
        line = c.line or 0
        rule = next((r for a, b, r in self.flag_spans.get(c.path, ()) if a <= line <= b), None)
        if rule is not None:
            return f"in code a code-intel flag showed ({rule})"
        if self.context_files.get(c.path) == "tests":  # with a line: only a test file; a partner's code was not shown
            return self._context_file(c.path)
        named = sorted(self.changed_names & self._words(c.path)) if is_test_path(c.path) else []
        return f"in a test that names changed `{named[0]}`" if named else ""

    def _context_file(self, path: str) -> str:
        return f"in a file the review's context named ({self.context_files[path]})"

    # -- 3: the names ----------------------------------------------------------------------------------------------

    def _names(self, c: Claim) -> tuple[bool, str]:
        known = self.known | self._words(c.path)
        missing = [n for n in self._placed(c) if len(n) >= 3 and n not in _UNCHECKED and n not in known]
        if missing:
            return False, f"places `{missing[0]}` in the repository, and the code has no such name at either side"
        return True, ""

    def _placed(self, c: Claim) -> list[str]:
        """The names the finding itself places in the repo: its symbol, and dotted names under a repo package."""
        placed = [_last(c.symbol)] if _NAME.fullmatch(c.symbol or "") else []
        return placed + [_last(n) for n in _ticked_spans(c.text) if "." in n and n.split(".")[0] in self.packages]

    # -- 4: the callers --------------------------------------------------------------------------------------------

    def _callers(self, c: Claim) -> tuple[bool, str]:
        paths = []
        for name in {_last(a or b) for a, b in _CALLER.findall(_complete(c.text))}:
            holds, path = self._caller(name)
            if not holds:
                return False, f"says `{name}` calls the changed code, but `{name}` reaches no changed symbol within {CLAIM_HOPS} calls"
            paths += [path] if path else []
        return True, "; ".join(paths)

    def _caller(self, name: str) -> tuple[bool, str]:
        """Whether a claimed caller *name* holds, and its path to the change. A name the graph lacks is unknown: it holds."""
        nodes = [*self.ctx.hix.by_name.get(name, []), *self.ctx.bix.by_name.get(name, [])]
        path = next((p for n in nodes if (p := self._path(n.id))), "")
        named = any(self._reaches_change(n.id, ix) for n in nodes for ix in (self.ctx.hix, self.ctx.bix))
        return not nodes or bool(path) or named, path

    def _path(self, sid: str) -> str:
        """``a → b → changed``: how *sid* reaches the change through callers, within ``CLAIM_HOPS`` ("" if it does not)."""
        chain = []
        while (r := self.callers.get(sid)) is not None and len(chain) <= CLAIM_HOPS:
            chain.append(qual_of(sid))
            sid = r.via
        return " → ".join([*chain, qual_of(sid)]) if chain else ""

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


_STRING = re.compile(r"""[rbuf]{0,2}(?:'[^'\\\n]*(?:\\.[^'\\\n]*)*'|"[^"\\\n]*(?:\\.[^"\\\n]*)*")""", re.IGNORECASE)


def code_names(lines: list[str], *, python: bool = True) -> set[str]:
    """The identifiers *lines* use as code: none from a comment, a string or a docstring (prose in a deleted block names
    ordinary words, and a claim about other code may use them too)."""
    names: set[str] = set()
    quote = ""
    for text in lines:
        code: list[str] = []
        while text:
            if quote:  # inside a triple-quoted string
                end = text.find(quote)
                text, quote = ("", quote) if end < 0 else (text[end + 3 :], "")
                continue
            starts = [i for i in (text.find('"""'), text.find("'''")) if i >= 0]
            if not starts:
                code.append(text)
                break
            i = min(starts)
            code.append(text[:i])
            quote, text = text[i : i + 3], text[i + 3 :]
        line = _STRING.sub(" ", " ".join(code))
        line = line.split("#", 1)[0] if python else line.split("//", 1)[0]
        names |= {w for w in _WORD.findall(line) if len(w) >= 3 and w not in _NOT_NAMES}
    return names


def _blocks(lines: set[int]) -> list[list[int]]:
    """*lines* as runs of consecutive numbers: the deleted blocks of a file."""
    runs: list[list[int]] = []
    for ln in sorted(lines):
        if runs and ln == runs[-1][-1] + 1:
            runs[-1].append(ln)
        else:
            runs.append([ln])
    return runs


def _last(name: str) -> str:
    return name.strip().removesuffix("()").split(".")[-1]


def _complete(text: str) -> str:
    """*text* without a backtick span left open at its end (a cut-off summary): only whole spans are read."""
    return text if text.count("`") % 2 == 0 else text[: text.rfind("`")]


def _ticked_spans(text: str) -> list[str]:
    """The dotted code names in *text*'s complete backtick spans (`shop.cart.total()` -> shop.cart.total)."""
    spans = (t.strip().removesuffix("()") for t in _TICKED.findall(_complete(text)))
    return [t for t in spans if _NAME.fullmatch(t)]
