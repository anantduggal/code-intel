"""The optional LLM pass of ``code-intel review --llm`` (synthesis extra, ``ANTHROPIC_API_KEY``).

The model gets the diff, the graph findings and the graph context per changed symbol (:mod:`code_intel.review.pack`)
and is asked for the problems the graph cannot see (logic, semantics, wrong values). Its findings are then checked
against the graph before they are kept: the cited ``path:line`` must exist on the side it names, and it must sit in
changed code or on a site the graph itself cited (a caller, an importer). A finding that points elsewhere is dropped
as unverifiable. Kept findings carry ``source: "llm"`` and a confidence below the graph's.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from code_intel.review.model import Evidence, Finding, Report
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


def build_prompt(diff_text: str, context: str | None, max_diff: int = 60_000, reach: str = "") -> str:
    if len(diff_text) > max_diff:
        diff_text = diff_text[:max_diff] + "\n… (diff truncated)"
    parts = [INSTRUCTIONS]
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
    complete: Callable[[str, str], str] | None = None,
    log: Callable[[str], None] = lambda _m: None,
) -> list[Finding]:
    """Run the LLM over the change with the graph context; append the verified findings to *report*.

    *reach* (:mod:`code_intel.review.reach`) is added after the graph context when given.
    ``complete(prompt, model) -> text`` is the model call (default: the Anthropic SDK); tests pass a fake.
    """
    from code_intel.review.engine import _merge

    if report.context is None:
        return []
    prompt = build_prompt(diff_text(repo, report.base_sha, report.head_sha), pack_context(report, report.context), reach=reach)
    if complete is None:
        complete = _anthropic_complete
    log(f"LLM pass: {len(prompt)} chars to {model}")
    raw = parse_findings(complete(prompt, model))
    kept = verify(raw, report)
    report.notes.append(f"LLM pass ({model}): {len(raw)} finding(s), {len(kept)} kept after the graph check")
    report.findings = _merge(report.findings + kept)
    return kept


def _anthropic_complete(prompt: str, model: str) -> str:
    from code_intel.extras import require

    sdk = require("synthesis", "anthropic")
    client = sdk.Anthropic()
    msg = client.messages.create(model=model, max_tokens=4000, messages=[{"role": "user", "content": prompt}])
    return "".join(getattr(b, "text", "") for b in msg.content)
