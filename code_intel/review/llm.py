"""The optional LLM pass of ``code-intel review --llm`` (synthesis extra, ``ANTHROPIC_API_KEY``).

The model gets the diff, the graph findings and the graph context per changed symbol (:mod:`code_intel.review.pack`)
and is asked for the problems the graph cannot see (logic, semantics, wrong values). Its findings are then checked
against the graph before they are kept: the cited ``path:line`` must exist on the side it names, and it must sit in
changed code or on a site the graph itself cited (a caller, an importer). A finding that points elsewhere is dropped
as unverifiable. Kept findings carry ``source: "llm"`` and a confidence below the graph's.

Two switches trade cost for recall. ``max_findings`` asks for at most that many findings, most likely real first.
``draws`` asks the model several times and keeps the union: a place more draws report ranks higher. Within that, the
model's own order is kept, so "most likely first" survives into the report's ranking.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from code_intel.review.model import SEVERITIES, Evidence, Finding, Report
from code_intel.review.pack import pack_context
from code_intel.review.snapshot import WORKTREE, git

DEFAULT_MODEL = "claude-sonnet-5-5"

INSTRUCTIONS = """You are reviewing a code change before it merges. Report only real problems this change \
introduces: code that will fail (import errors, wrong call arguments, missing names), behaviour that changed \
wrongly, or code that is never used. No style comments, no praise, no summary.

Answer with one JSON object and nothing else:
{"findings": [{"path": "<file>", "line": <line in the new file, or the old file for removed code>, \
"severity": "error|warning|info", "symbol": "<function or class name>", "title": "<one sentence>"}]}
Use "error" for something that breaks at runtime, "warning" for a likely bug or risk, "info" for a note.
If you find nothing, answer {"findings": []}."""

GRAPH_NOTE = """Below the diff is the code graph of the repository at both sides of the change: for each changed \
symbol, its callers (with the calling line, including files the diff does not touch), the tests that reach it, \
and findings the graph checks already made. Treat the graph findings as verified facts; you may confirm them, \
refine them, or add problems the graph cannot see (logic, semantics, wrong values). Do not repeat a graph finding \
unless you add something."""


REACH_NOTE = """Last is code the diff does not show: the changed symbols' callers one hop up and callees two hops \
down, with line numbers. Use it to follow what the changed code passes values to and what passes values in."""


RANKED = "Report at most {n} findings, the one most likely to be a real problem first."
NEAR_LINES = 2  # draws that cite lines this close in one file report the same place
_VOTE_BONUS = 0.15  # confidence a place gains when every draw reports it (still below the graph's checks)
_RANK_STEP = 0.01  # confidence a finding loses per place before it in its draw, so the model's order is kept


def build_prompt(diff_text: str, context: str | None, max_diff: int = 60_000, reach: str = "", max_findings: int | None = None) -> str:
    if len(diff_text) > max_diff:
        diff_text = diff_text[:max_diff] + "\n… (diff truncated)"
    parts = [INSTRUCTIONS] + ([RANKED.format(n=max_findings)] if max_findings else [])
    if context is not None:
        parts += ["", GRAPH_NOTE]
    parts += ["", "## Diff", "```diff", diff_text, "```"]
    if context is not None:
        parts += ["", "## Code graph", context or "(no changed symbols)"]
    if reach:
        parts += ["", "## Code outside the diff", REACH_NOTE, "", reach]
    return "\n".join(parts)


def parse_findings(text: str) -> list[dict[str, Any]]:
    """The ``findings`` list of the first JSON object in *text* (tolerant of prose around it)."""
    m = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not m:
        return []
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    out = []
    for f in data.get("findings", []) if isinstance(data, dict) else []:
        if not isinstance(f, dict):
            continue
        try:
            line = int(f["line"]) if f.get("line") is not None else None
        except (TypeError, ValueError):
            line = None
        sev = str(f.get("severity", "info")).lower()
        out.append(
            {
                "path": str(f.get("path", "")).removeprefix("b/").removeprefix("a/"),
                "line": line,
                "severity": sev if sev in ("error", "warning", "info") else "info",
                "symbol": str(f.get("symbol", "")),
                "title": str(f.get("title", ""))[:300],
            }
        )
    return out


def _cited_sites(report: Report) -> set[tuple[str, int]]:
    return {(e.path, e.line) for f in report.findings for e in f.evidence if e.line}


def verify(raw: list[dict[str, Any]], report: Report) -> list[Finding]:
    """Keep the LLM findings whose location the graph can vouch for (changed code, or a site the graph cited)."""
    ctx = report.context
    if ctx is None:
        return []
    cited = _cited_sites(report)
    out: list[Finding] = []
    for f in raw:
        path, line = f["path"], f["line"]
        if not path or not line:
            continue
        side, snap = "RIGHT", ctx.head
        if not (1 <= line <= len(ctx.head.lines(path))):
            side, snap = "LEFT", ctx.base
            if not (1 <= line <= len(ctx.base.lines(path))):
                continue
        lines = ctx.added_by_file.get(path, set()) if side == "RIGHT" else ctx.removed_by_file.get(path, set())
        ix = ctx.hix if side == "RIGHT" else ctx.bix
        owners = [n for n in ix.by_file.get(path, []) if (n.start_line or 0) <= line <= (n.end_line or 0)]
        in_changed_symbol = any(n.id in ctx.modified_ids or n.id in ctx.added_ids or n.id in ctx.removed_ids for n in owners)
        if not (line in lines or (path, line) in cited or in_changed_symbol):
            continue
        text = snap.line(path, line).strip()
        conf = 0.5 + (0.1 if f["symbol"] and f["symbol"].split(".")[-1] in text else 0.0)
        out.append(
            Finding(
                rule="llm",
                severity=f["severity"],
                confidence=conf,
                title=f["title"] or "LLM finding",
                message="Found by the LLM pass; its location is in this change or on a site the graph cited.",
                path=path,
                line=line,
                side=side,
                symbol=next((n.id for n in sorted(owners, key=lambda n: (n.end_line or 0) - (n.start_line or 0))), ""),
                evidence=[Evidence(path, line, "cited by the LLM", text[:160], side, "llm", line in lines)],
                source="llm",
            )
        )
    return out


def diff_text(repo: Path, base_sha: str, head_sha: str) -> str:
    args = ["diff", "--no-color", "--no-ext-diff", "-U3", "-M", "--end-of-options", base_sha]
    if head_sha != WORKTREE:
        args.append(head_sha)
    return str(git(repo, *args))


def llm_pass(
    repo: Path,
    report: Report,
    *,
    model: str = DEFAULT_MODEL,
    reach: str = "",
    max_findings: int | None = None,
    draws: int = 1,
    complete: Callable[[str, str], str] | None = None,
    log: Callable[[str], None] = lambda _m: None,
) -> list[Finding]:
    """Run the LLM over the change with the graph context; append the verified findings to *report*.

    *reach* (:mod:`code_intel.review.reach`) is added after the graph context when given. *max_findings* and *draws*
    are the module's two switches. ``complete(prompt, model) -> text`` is the model call (default: the Anthropic SDK);
    tests pass a fake.
    """
    from code_intel.review.engine import _merge

    if report.context is None:
        return []
    prompt = build_prompt(
        diff_text(repo, report.base_sha, report.head_sha),
        pack_context(report, report.context),
        reach=reach,
        max_findings=max_findings,
    )
    log(f"LLM pass: {len(prompt)} chars to {model}, {draws} draw(s)")
    answers = _ask(complete or _anthropic_complete, prompt, model, draws)
    raw = [parse_findings(a) for a in answers]
    kept = union([verify(r, report) for r in raw])
    asked = f"{model}, {len(answers)} of {draws} draws" if draws > 1 else model
    report.notes.append(
        f"LLM pass ({asked}): {sum(map(len, raw))} finding(s), {len(kept)} kept after the graph check"
        + (" and the union" if draws > 1 else "")
    )
    report.findings = _merge(report.findings + kept)
    return kept


def _ask(complete: Callable[[str, str], str], prompt: str, model: str, draws: int) -> list[str]:
    """The answers of *draws* parallel calls. A failed call is left out; if every call fails, the first error is raised."""
    with ThreadPoolExecutor(max_workers=max(1, draws)) as pool:
        futures = [pool.submit(complete, prompt, model) for _ in range(max(1, draws))]
    errors = [e for f in futures if (e := f.exception()) is not None]
    answers = [f.result() for f in futures if f.exception() is None]
    if not answers:
        raise errors[0]
    return answers


@dataclass
class _Place:
    """One place the draws reported: its first finding, the draws that reported it, its best rank in any of them."""

    finding: Finding
    draws: set[int] = field(default_factory=set)
    rank: int = 0


def union(draws: list[list[Finding]]) -> list[Finding]:
    """One finding per place the draws report, best first: by how many draws report it, then by its best rank.

    Two findings are one place when they cite the same side of a file within ``NEAR_LINES`` lines. The place keeps its
    first finding, raised to the worst severity any draw gave it, with every draw's evidence. Its confidence rises
    with the share of draws that report it and falls with its rank, so ``Report.ranked`` keeps this order within a
    severity."""
    places: list[_Place] = []
    for d, found in enumerate(draws):
        for rank, f in enumerate(found):
            place = next((p for p in places if _same_place(p.finding, f)), None)
            if place is None:
                places.append(_Place(f, {d}, rank))
                continue
            place.draws.add(d)
            place.rank = min(place.rank, rank)
            _absorb(place.finding, f)
    places.sort(key=lambda p: (-len(p.draws), p.rank))
    share = max(1, len(draws) - 1)
    for p in places:
        p.finding.confidence += _VOTE_BONUS * (len(p.draws) - 1) / share - _RANK_STEP * min(p.rank, 10)
    return [p.finding for p in places]


def _same_place(a: Finding, b: Finding) -> bool:
    return a.path == b.path and a.side == b.side and abs((a.line or 0) - (b.line or 0)) <= NEAR_LINES


def _absorb(into: Finding, other: Finding) -> None:
    if SEVERITIES.index(other.severity) < SEVERITIES.index(into.severity):  # SEVERITIES runs worst first
        into.severity = other.severity
    seen = {(e.path, e.line) for e in into.evidence}
    into.evidence.extend(e for e in other.evidence if (e.path, e.line) not in seen)


def _anthropic_complete(prompt: str, model: str) -> str:
    from code_intel.extras import require

    sdk = require("synthesis", "anthropic")
    client = sdk.Anthropic()
    msg = client.messages.create(model=model, max_tokens=4000, messages=[{"role": "user", "content": prompt}])
    return "".join(getattr(b, "text", "") for b in msg.content)
