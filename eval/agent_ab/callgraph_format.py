"""The normalized call-graph JSON that impact tasks are generated from, shared by every oracle adapter.

One graph per fixture: provenance (where the oracle's input came from), first-party function/method ``defs`` and one
``calls`` row per call site between them, plus what was ``dropped`` and why. Adapters (``callgraph_go``,
``callgraph_scip``) only decide which definitions and call sites exist; ids, ``dup`` flags, ``kind``, the call-site
text, the stats and the file layout are decided here, so every language reads the same.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import NotRequired, TypedDict


class Def(TypedDict):
    """A first-party function or method."""

    id: str  # "<file>::<qual>", with "@<line>" when the file defines the qual more than once
    file: str
    qual: str  # Func, Type.Method (Python nests classes: Outer.Inner.method)
    line: int  # the line of the definition's name (func / fn / def line)
    end_line: int
    kind: str  # "function" | "method"
    test: bool
    dup: NotRequired[bool]
    symbol: NotRequired[str]  # the oracle's own symbol (SCIP)
    generated: NotRequired[bool]  # defined by a macro expansion; line is where the macro names it


class Call(TypedDict):
    """One call site: caller and callee are def ids."""

    caller: str
    callee: str
    file: str
    line: int
    text: str  # the stripped source line at file:line


@dataclass
class DefDraft:
    """A definition before it is named: adapters fill these in, :func:`name_defs` turns them into :class:`Def`."""

    file: str
    qual: str
    line: int
    end_line: int
    test: bool
    symbol: str | None = None
    generated: bool = False  # made by a macro expansion: ``line`` is the macro call's token, not a fn line


@dataclass
class SourceFiles:
    """Lines of the checkout's files, split on ``\\n`` only: oracles count \\n-terminated lines, and
    ``str.splitlines`` would also break at form feeds and U+2028, shifting every line after them."""

    repo: Path
    _lines: dict[str, list[str]] = field(default_factory=dict)

    def lines(self, rel: str) -> list[str]:
        """The file's lines, without line terminators (read once)."""
        if rel not in self._lines:
            text = (self.repo / rel).read_text(errors="replace")
            self._lines[rel] = [ln.rstrip("\r") for ln in text.split("\n")]
        return self._lines[rel]

    def has(self, rel: str) -> bool:
        """Whether the checkout holds the file (an index may name files that are not in it)."""
        return (self.repo / rel).is_file()

    def text(self, rel: str) -> str:
        """The file's text with ``\n`` line ends, so offsets agree with :meth:`lines`."""
        return "\n".join(self.lines(rel))

    def call(self, caller: Def, callee: Def, rel: str, line: int) -> Call:
        """A call row for the site at 1-based ``line`` of ``rel``."""
        lines = self.lines(rel)
        text = lines[line - 1].strip() if 0 < line <= len(lines) else ""
        return {
            "caller": caller["id"],
            "callee": callee["id"],
            "file": rel,
            "line": line,
            "text": text,
        }


def name_defs(drafts: Iterable[DefDraft]) -> list[Def]:
    """Ids, kinds and ``dup`` flags for definitions, in the drafts' order. Two definitions of one qual in one file
    (``impl From<A> for T`` and ``impl From<B> for T``, several Go ``init``) both stay, flagged ``dup``, with the line
    in the id so ids stay unique."""
    drafts = list(drafts)
    per_file = Counter((d.file, d.qual) for d in drafts)
    out: list[Def] = []
    for d in drafts:
        dup = per_file[(d.file, d.qual)] > 1
        rec: Def = {
            "id": f"{d.file}::{d.qual}" + (f"@{d.line}" if dup else ""),
            "file": d.file,
            "qual": d.qual,
            "line": d.line,
            "end_line": d.end_line,
            "kind": "method" if "." in d.qual else "function",
            "test": d.test,
        }
        if dup:
            rec["dup"] = True
        if d.symbol is not None:
            rec["symbol"] = d.symbol
        if d.generated:
            rec["generated"] = True
        out.append(rec)
    return out


@dataclass
class Graph:
    """What an adapter produces; :func:`render` adds provenance and stats."""

    language: str
    defs: list[Def]
    calls: list[Call]
    dropped: Counter  # call sites between first-party code that have no row, by reason
    notes: Counter = field(default_factory=Counter)  # everything else worth knowing (rows outside scope, dedups)
    extra_stats: dict = field(default_factory=dict)
    oracle: str = ""  # what the oracle input says about itself; --oracle overrides it


def render(args: argparse.Namespace, graph: Graph) -> dict:
    """The JSON document, keys in the published order."""
    oracle = args.oracle or graph.oracle
    if not oracle:
        raise ValueError("--oracle is required: the oracle input does not name itself")
    test_ids = {d["id"] for d in graph.defs if d["test"]}
    stats = {
        "defs": len(graph.defs),
        "defs_non_test": len(graph.defs) - len(test_ids),
        "defs_dup": sum(1 for d in graph.defs if d.get("dup")),
        "calls": len(graph.calls),
        "calls_from_test": sum(1 for c in graph.calls if c["caller"] in test_ids),
        "dropped": sum(graph.dropped.values()),
        "dropped_by_reason": dict(graph.dropped),
        "notes": dict(graph.notes),
        **graph.extra_stats,
    }
    return {
        "fixture": args.fixture,
        "language": graph.language,
        "repo_url": args.repo_url,
        "sha": args.sha,
        "oracle": oracle,
        "made_by": args.made_by,
        "defs": graph.defs,
        "calls": graph.calls,
        "dropped": dict(graph.dropped),
        "stats": stats,
    }


def provenance_parser(module_doc: str | None) -> argparse.ArgumentParser:
    """A parser with the provenance options every adapter takes, described by the first paragraph of the adapter's
    module docstring; the adapter adds its input options."""
    ap = argparse.ArgumentParser(description=(module_doc or "").split("\n\n")[0])
    ap.add_argument("--fixture", required=True)
    ap.add_argument("--repo-url", required=True)
    ap.add_argument("--sha", required=True, help="full 40-character commit of the checkout")
    ap.add_argument(
        "--oracle",
        help="the oracle and its version (default: what the oracle input says)",
    )
    ap.add_argument(
        "--made-by",
        required=True,
        help="the exact command(s) that produced the oracle input",
    )
    ap.add_argument("--out", required=True, type=Path)
    return ap


def run_cli(
    ap: argparse.ArgumentParser,
    convert: Callable[[argparse.Namespace], Graph],
    argv: list[str] | None,
) -> int:
    """Parse, convert, write. Failures inside raise ValueError/OSError; here they become one stderr line and exit
    code 2, the only error style the adapters have."""
    args = ap.parse_args(argv)
    try:
        if not re.fullmatch(r"[0-9a-f]{40}", args.sha):
            raise ValueError(f"--sha must be a full 40-character commit, got {args.sha!r}")
        doc = render(args, convert(args))
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(doc, indent=1) + "\n")
    except (ValueError, OSError) as e:
        print(f"{ap.prog}: {e}", file=sys.stderr)
        return 2
    s = doc["stats"]
    print(
        f"{args.fixture}: defs {s['defs']} (non-test {s['defs_non_test']}), calls {s['calls']}, "
        f"dropped {s['dropped_by_reason']}, notes {s['notes']}",
        file=sys.stderr,
    )
    return 0
