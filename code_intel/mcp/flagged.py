"""The places code-intel flagged on a change, put first in every reply of the MCP server that names them.

A model reviewing a change in a loop calls search, context, callers and impact. Their replies name dozens of places in
prose, with no mark on the ones code-intel's checks flagged, so a reply can name the place where the bug is and still
rank it deep. Given the change's review context (``code-intel review-context BASE..HEAD --format json``, the file
named by :data:`ENV`), each reply that names a flagged place starts with those places, in the flags' rank order, each
marked ``[<id>] <rule>`` (the words review_context's own FLAGGED PLACES list uses); then :data:`DIVIDER` and the
reply as before, those lines marked ``FLAG [<id>] <rule>``. A
reply that names none, and every reply without the file, is unchanged.

A place is flagged when it is within :data:`NEAR` lines of a flag's proof site or its own place, or when it is the
first line of the symbol that holds one (a row names a symbol by its definition's line).
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from search.symbols import SymbolIndex

logger = logging.getLogger(__name__)

#: The review context of the change being reviewed, as ``code-intel review-context --format json`` writes it.
ENV = "CODE_INTEL_REVIEW_CONTEXT"
#: A place this many lines from a flagged site is that site.
NEAR = 2
#: At most this many flagged places are put first in one reply.
TOP = 8
DIVIDER = "--- the full reply ---"
#: ``path:line`` as the replies write a place: ``name [path:line]``, ``(path:line)``, ``path:line-last``.
_PLACE = re.compile(r"((?:[\w.@+-]+/)*[\w.@+-]+\.[A-Za-z]\w*):(\d+)")
#: A row's own list number or heading marks, dropped when the row is listed again under FLAGGED PLACES.
_ROW_MARK = re.compile(r"^(?:#+|\d+\.|[-*])\s+")


@dataclass(frozen=True)
class Flag:
    id: str
    rule: str
    rank: int

    def mark(self) -> str:
        return f"[{self.id}] {self.rule}".rstrip()


class Flagged:
    """The flagged places of one change: each flag's proof sites and own place, and the first line of the symbol
    that holds each of them (from the symbol index, when there is one)."""

    def __init__(self, ctx: Mapping[str, Any], symbols: SymbolIndex | None = None):
        self.sites: dict[str, list[tuple[int, Flag]]] = {}
        ranked = sorted(ctx.get("flags") or [], key=lambda f: f.get("rank", 10**6))
        for n, f in enumerate(ranked, 1):
            rank = _int(f.get("rank"))
            flag = Flag(str(f.get("id") or ""), str(f.get("rule") or ""), n if rank is None else rank)
            for p in [*(f.get("proof") or []), f]:
                line = _int(p.get("line"))
                if p.get("path") and line is not None:
                    self.sites.setdefault(str(p["path"]), []).append((line, flag))
        self.defs: dict[tuple[str, int], list[Flag]] = {}
        if symbols is not None:
            held: dict[str, list[tuple[int, int]]] = {}
            for e in symbols.entries.values():
                if e.file_path in self.sites and e.start_line is not None and e.end_line is not None:
                    held.setdefault(e.file_path, []).append((e.start_line, e.end_line))
            for path, hits in self.sites.items():
                for line, flag in hits:
                    spans = [(a, b) for a, b in held.get(path, ()) if a <= line <= b]
                    if spans:  # the innermost symbol: the one that starts last
                        self.defs.setdefault((path, max(spans)[0]), []).append(flag)

    @classmethod
    def load(cls, symbols: SymbolIndex | None = None, env: Mapping[str, str] | None = None) -> Flagged | None:
        """The flagged places of the file :data:`ENV` names, or None when it names none (replies stay as they are)."""
        name = (os.environ if env is None else env).get(ENV)
        if not name:
            return None
        try:
            return cls(json.loads(Path(name).read_text()), symbols)
        except (OSError, ValueError, TypeError, AttributeError):
            logger.warning("%s=%s is not a review context; replies are not marked", ENV, name, exc_info=True)
            return None

    def flags_at(self, path: str, line: int) -> list[Flag]:
        """The flags on ``path:line``, best rank first."""
        found = {f for at, f in self.sites.get(path, ()) if abs(at - line) <= NEAR}
        found.update(self.defs.get((path, line), ()))
        return sorted(found, key=lambda f: (f.rank, f.id))

    def mark(self, reply: str) -> str:
        """*reply* with the flagged places it names first, then :data:`DIVIDER` and the reply, those lines marked."""
        lines = reply.split("\n")
        marked: dict[int, list[Flag]] = {}
        for i, line in enumerate(lines):
            flags = {f for m in _PLACE.finditer(line) for f in self.flags_at(m[1], int(m[2]))}
            if flags:
                marked[i] = sorted(flags, key=lambda f: (f.rank, f.id))
        if not marked:
            return reply

        def marks(i: int) -> str:
            return "; ".join(f.mark() for f in marked[i][:2])

        first = sorted(marked, key=lambda i: (marked[i][0].rank, i))[:TOP]
        head = ["## FLAGGED PLACES in this reply (code-intel's checks flagged them on this change; check these first)"]
        head += [f"FLAG {n}. {_ROW_MARK.sub('', lines[i].strip())}  {marks(i)}" for n, i in enumerate(first, 1)]
        body = [f"{line.rstrip()}  FLAG {marks(i)}" if i in marked else line for i, line in enumerate(lines)]
        return "\n".join([*head, "", DIVIDER, "", *body])


def _int(x: Any) -> int | None:
    try:
        return int(x)
    except (TypeError, ValueError):
        return None
