"""code-intel's own review findings for a change, numbered, for a model that must answer each one.

A review agent that only reads code-intel's flags can pass over what code-intel's review concluded. This reads a
stored review output (``code-intel review --format json``, or a list of its issues), takes the change's issues in the
order the review ranked them, and numbers them F1, F2, ..., each with all its evidence rows. The review skill shows the list when it loads and asks for a
CONFIRMED or REFUTED line on every number. Each site is written ``(path:line)``, as in the review context, so a tool
relay keeps it. The bugs already there and the design notes are not listed: they are not this change's findings.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

SCHEMA = "code-intel.review-findings/1"
HEADING = "## CODE-INTEL FINDINGS:"
#: a finding with no ``source`` came from the model's pass of code-intel's review
_SOURCE = {"graph": "from code-intel's checks"}


def load(path: Path) -> list[dict[str, Any]]:
    """The change's issues in *path*, in the review's order: its ``issues`` list, or the file itself when it is a list.
    ValueError when the file is not JSON or holds neither."""
    data = json.loads(path.read_text())  # json.JSONDecodeError is a ValueError
    issues = data if isinstance(data, list) else data.get("issues") if isinstance(data, dict) else None
    if not isinstance(issues, list) or not all(isinstance(i, dict) for i in issues):
        raise ValueError(f"{path} is not a code-intel review output: no list of issues")
    return issues


def numbered(issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each issue as ``F<n>``, in order. An issue's own ``id`` (some stored outputs carry one) is kept as ``review_id``,
    so a harness can join the model's answer back to it; it never replaces the number the model answers to."""
    return [{**issue, "id": f"F{n}", **({"review_id": issue["id"]} if "id" in issue else {})} for n, issue in enumerate(issues, 1)]


def as_json(rows: list[dict[str, Any]] | None) -> dict[str, Any]:
    """``given`` is False when no review output was given: no findings, as distinct from a review that found none."""
    return {"schema": SCHEMA, "given": rows is not None, "findings": rows or []}


def markdown(rows: list[dict[str, Any]] | None) -> str:
    if rows is None:
        return (
            f"{HEADING} none given (no stored code-intel review of this change: set CODE_INTEL_REVIEW_FINDINGS to "
            "the output of `code-intel review --format json`)"
        )
    last = f": answer each one, F1 to F{len(rows)}" if rows else ""
    lines = [f"{HEADING} {len(rows)} of {len(rows)} raised by code-intel's review of this change{last}"]
    for row in rows:  # every finding, each with every evidence row: none is cut for length
        lines.append(_head(row))
        lines += [f"    evidence: {_cite(c)}" for c in row.get("evidence") or []]
        lines += [f"    the author says: {row['author_says']}"] if row.get("author_says") else []
    return "\n".join(lines)


def _head(row: dict[str, Any]) -> str:
    """``F1. MAJOR (path:line) in symbol: what. Fix: fix`` (``, base`` for a line the change deleted)."""
    side = ", base" if row.get("side") == "LEFT" else ""
    place = f"({row.get('path', '')}:{row['line']}{side})" if row.get("line") else f"({row.get('path', '')})"
    who = _SOURCE.get(str(row.get("source") or ""), f"in {row['symbol']}" if row.get("symbol") else "")
    fix = f" Fix: {row['fix']}" if row.get("fix") else ""
    return f"{row['id']}. {str(row.get('severity', '')).upper()} {place}{' ' + who if who else ''}: {row.get('what', '')}{fix}"


def _cite(c: dict[str, Any]) -> str:
    """``(path:line) symbol: text [fact]``: the evidence row as the review gave it."""
    place = f"({c['path']}:{c['line']}) " if c.get("path") and c.get("line") else ""
    symbol = f"{c['symbol']}: " if c.get("symbol") else ""
    fact = f" [{c['fact']}]" if c.get("fact") else ""
    return f"{place}{symbol}{c.get('text', '')}{fact}"
