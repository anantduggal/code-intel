"""The review skills as flags for ``review_context``: one per (skill, target), in the ``code-intel.review-context/1``
flag shape.

A flag re-packages what a matched skill already holds, with nothing inferred and no model called:
- its target;
- the graph finding it wraps, as proof;
- the facts behind its views, as context.

Where a finding of a rule the skill fires on (its ``fact:`` triggers) sits on the target, the flag takes that rule and
the finding's own id, so it merges into the finding's flag and adds context to it. A skill with no finding on its target
is a hypothesis to check: rule ``skill:<name>``, at a low prior, ranked after every finding.
"""

from __future__ import annotations

from typing import Any

from code_intel.review import views
from code_intel.review.model import Finding
from code_intel.review.skills import Match, change_of, match

# skill -> flag kind. A skill joins once its checks reach the evidence for the defects it names. config-keys stays out
# while its finding often misses the places a key is named (strings, comments, beyond its site cap).
FLAG_KINDS = {"async-contract": "async", "model-fields": "field"}
PRIOR = ("info", 0.5)  # severity and confidence of a flag no finding backs: unmeasured, so below every finding


def flags(report) -> list[dict[str, Any]]:
    """One flag per (generating skill, symbol target) of *report*'s change; none without a graph."""
    ctx = report.context
    if ctx is None:
        return []
    found = {(f.rule, f.symbol): f for f in report.findings}
    out = []
    for m in match(change_of(report)):
        kind = FLAG_KINDS.get(m.skill.name)
        if kind is None:
            continue
        wraps = [t["fact"] for t in m.skill.triggers if "fact" in t]
        for target in m.targets:
            node = ctx.hix.symbols.get(target) or ctx.bix.symbols.get(target)
            if node is not None:  # a file or a change-wide fact has no symbol to flag
                finding = next((found[(r, target)] for r in wraps if (r, target) in found), None)
                out.append(_flag(report, m, kind, target, node, finding))
    return out


def _flag(report, m: Match, kind: str, target: str, node, finding: Finding | None) -> dict[str, Any]:
    ctx = report.context
    severity, confidence = (finding.severity, finding.confidence) if finding else PRIOR
    anchor = finding or Finding(f"skill:{m.skill.name}", severity, confidence, "", "", node.file_path, node.start_line, symbol=target)
    return {
        "id": anchor.id,
        "rule": anchor.rule,
        "kind": kind,
        "section": "in-pr",
        "severity": severity,
        "confidence": confidence,
        "symbol": target,
        "path": node.file_path,
        "line": node.start_line,
        "title": finding.title if finding else f"{m.skill.description} ({'; '.join(m.why)})",
        "proof": [
            {"path": e.path, "line": e.line, "in_pr": e.in_diff, "note": e.note, "snippet": e.snippet}
            for e in (finding.evidence if finding else [])
        ],
        "context": [item for view in m.skill.views for item in _CONTEXT[view](report, ctx, target, node)],
    }


def _callers(report, ctx, target: str, node) -> list[dict[str, Any]]:
    """Each call site of the target, and whether the function it sits in is async (what the [callers] view shows)."""
    items = []
    for f in views.caller_facts_of(report, ctx, target):
        fn = views.enclosing(ctx.hix, f.path, f.line)
        where = f"{'an async' if fn.is_async else 'a sync'} function" if fn is not None else "module level"
        items.append(
            {
                "kind": "caller",
                "path": f.path,
                "line": f.line,
                "end_line": f.line,
                "symbol": fn.id if fn else "",
                "in_pr": ctx.in_diff(f.path, f.line),
                "why": f"calls `{node.name}` from {where}",
                "code": ctx.head.line(f.path, f.line),
            }
        )
    return items


def _contract(report, ctx, target: str, node) -> list[dict[str, Any]]:
    """The target's contract at base and head (what the [contract] view shows), when it is a function."""
    shown = views.REGISTRY["contract"](report, ctx, target)
    return (
        [
            {
                "kind": "definition",
                "path": node.file_path,
                "line": node.start_line,
                "end_line": node.end_line,
                "symbol": target,
                "in_pr": ctx.in_diff(node.file_path, node.start_line),
                "why": "its contract at base and head",
                "code": "\n".join(shown),
            }
        ]
        if shown
        else []
    )


_CONTEXT = {"callers": _callers, "contract": _contract}
