"""Design notes: the design decisions a change makes, each with its alternative and why, backed by the project's own
docs and code (``review --docs-context``).

A review that only hunts defects misses half of what a good reviewer says: a cache per process where the docs
promise one per request, a flag where the project's other commands take a subcommand. With the project's docs in its
evidence (:mod:`code_intel.review.docs`), the model is asked, in the same call as the issues, for the decisions the
change makes: for each, the CHOICE, the ALTERNATIVE it passes over, and WHY the choice fits or goes against what the
project says its code is for (a cited doc passage) and what its code does. A decision that breaks something is an
issue, not a design note.

Grounding decides what is shown, as for issues:
- a note must quote the changed line that makes the choice: the place is on or near a changed line or inside a changed
  symbol, and the quoted code is there (at the head, or at the base for removed code);
- a cited id counts only when the review listed that fact; a cited doc passage is the note's docs backing;
- a note that fails goes to NOTES as "design note not grounded (reason)" and is counted, never shown as a design note;
- notes from several draws at the same place are one decision: the first is kept.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from code_intel.review.replies import plain_escapes
from code_intel.review.verify import Verifier, claim_of

if TYPE_CHECKING:
    from code_intel.review.model import Report

MAX_NOTES = 3  # design notes shown: the decisions that matter, not a second list of issues
NEAR = 2  # lines: notes this close in one file are about one decision
QUOTE_MIN = 8  # characters: a shorter quote would be found in almost any code, so it must be the whole line cited
QUOTE_WINDOW = 3  # lines either side of the cited line where the quote may sit
_IN_CHANGE = ("changed line", "inside changed")  # the verifier's reasons for a place in the change itself
_ID = re.compile(r"\[?((?:doc|caller|callee|test|result|history|fix):[^\]\s]+)\]?")

ASK = (
    ' Also report, as "design", the design decisions this change makes, at most {n}: for each, the choice it makes, '
    "the alternative it passes over, and why the choice fits or goes against what the project says its code is for "
    "(cite a listed doc passage by its [id]) and what its code does elsewhere. Quote the changed line that makes the "
    "choice. A decision that breaks something is an issue, not a design note; report no design note rather than "
    "restate the diff."
)
SCHEMA = (
    ', "design": [{"choice": "<one sentence>", "alternative": "<one sentence>", "why": "<one sentence>", '
    '"path": "<file>", "line": <the line that makes the choice>, "text": "<that line of code, quoted>", '
    '"facts": ["<the [id] of a listed doc passage or fact that backs it>"]}]'
)


@dataclass
class DesignNote:
    """One decision the change makes: the choice, the alternative, why, its place, and what backs it."""

    choice: str
    alternative: str
    why: str
    path: str
    line: int | None
    text: str  # the quoted line that makes the choice
    backing: list[str] = field(default_factory=list)  # ids of listed facts that back it ("doc:..." = the project's docs)

    @property
    def docs(self) -> list[str]:
        return [b for b in self.backing if b.startswith("doc:")]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_design(text: str) -> list[dict[str, Any]]:
    """The ``design`` list of the first JSON object in *text* (tolerant of prose around it)."""
    m = re.search(r"\{.*\}", plain_escapes(text), re.DOTALL)
    try:
        data = json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        return []
    rows = data.get("design", []) if isinstance(data, dict) else []
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def ground_design(raw: list[dict[str, Any]], report: Report) -> tuple[list[DesignNote], list[str]]:
    """The notes whose place and quote hold, at most ``MAX_NOTES``, one per decision; the others as NOTES lines."""
    ctx = report.context
    verifier, listed = Verifier(ctx, report), {f.id for f in report.facts}
    kept: list[DesignNote] = []
    notes: list[str] = []
    for r in raw:
        note = _note(r, listed)
        why_not = _ungrounded(note, verifier, ctx)
        if why_not:
            notes.append(f"design note not grounded ({why_not}): {note.choice}")
        elif not any(_same(note, k) for k in kept):
            kept.append(note)
    report.stats["design"] = {"asked": len(raw), "kept": min(len(kept), MAX_NOTES), "not_grounded": len(notes)}
    return kept[:MAX_NOTES], notes


def _note(r: dict[str, Any], listed: set[str]) -> DesignNote:
    line = r.get("line")
    ids = [m.group(1) for f in r.get("facts") or [] if (m := _ID.search(str(f)))]
    return DesignNote(
        _one(r.get("choice")),
        _one(r.get("alternative")),
        _one(r.get("why")),
        str(r.get("path") or "").removeprefix("b/").removeprefix("a/"),
        int(line) if isinstance(line, int | float) or (isinstance(line, str) and line.isdigit()) else None,
        _one(r.get("text")),
        list(dict.fromkeys(i for i in ids if i in listed)),
    )


def _ungrounded(note: DesignNote, verifier: Verifier, ctx: Any) -> str:
    """Why *note* cannot be shown, or "" when its place is in the change and its quote is there."""
    if not (note.choice and note.alternative and note.why):
        return "no choice, alternative or why"
    if note.line is None:
        return "no line"
    verdict = verifier(claim_of({"path": note.path, "line": note.line, "title": "", "symbol": ""}))
    if not verdict["kept"] or not any(k in verdict["reason"] for k in _IN_CHANGE):
        return verdict["reason"] if not verdict["kept"] else f"{note.path}:{note.line} is not in the change"
    if not _quoted(note, ctx):
        return f"the quoted line is not at {note.path}:{note.line}"
    return ""


def _quoted(note: DesignNote, ctx: Any) -> bool:
    """The note's quote is code within ``QUOTE_WINDOW`` lines of its line, at the head or at the base; one shorter than
    ``QUOTE_MIN`` only as the whole line itself."""
    quote = _flat(note.text.strip().strip("`'\"").removeprefix("+").removeprefix("-"))
    if not quote or note.line is None:
        return False
    for lines in (ctx.head.lines(note.path), ctx.base.lines(note.path)):
        cited, near = lines[note.line - 1 : note.line], lines[max(0, note.line - 1 - QUOTE_WINDOW) : note.line + QUOTE_WINDOW]
        if quote == _flat(" ".join(cited)) or (len(quote) >= QUOTE_MIN and quote in _flat(" ".join(near))):
            return True
    return False


def _same(a: DesignNote, b: DesignNote) -> bool:
    return a.path == b.path and a.line is not None and b.line is not None and abs(a.line - b.line) <= NEAR


def _one(v: Any) -> str:
    return " ".join(str(v or "").split())


def _flat(text: str) -> str:
    return " ".join(text.split())
