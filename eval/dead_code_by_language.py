"""How many functions and methods a build reports dead, suspected or alive, per language.

Dead code is only as good as its roots. A language whose entry points it does not model (Rust trait impls, `main`,
a library's public API) can come out mostly "dead". This counts the statuses of one graph so that can be measured
before and after a change (docs/decisions/0012-dead-code-roots-before-dead-code.md).

usage: python -m eval.dead_code_by_language GRAPH_DIR [--language rust] [--json]

GRAPH_DIR is the folder of a built graph (the parent of graph.db). Symbols without a dead_status (left out of dead
code, e.g. ``dead_code_roots: false``) are counted as "skipped".
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict

_KINDS = ("Function", "Method")


def counts(graph_dir: str, language: str | None = None) -> dict[str, dict[str, int]]:
    """{language: {status: n, "total": n}} over Function and Method nodes."""
    from code_intel.graph_diff import load_graph

    out: dict[str, Counter] = defaultdict(Counter)
    for node in load_graph(graph_dir).iter_nodes():
        meta = node.metadata or {}
        lang = meta.get("language") or "python"
        if node.kind.value not in _KINDS or (language and lang != language):
            continue
        out[lang][meta.get("dead_status") or "skipped"] += 1
        out[lang]["total"] += 1
    return {lang: dict(sorted(c.items())) for lang, c in sorted(out.items())}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("graph_dir")
    ap.add_argument("--language", default=None, help="Only this language (as in node metadata, e.g. rust)")
    ap.add_argument("--json", action="store_true", help="Print JSON")
    args = ap.parse_args(argv)
    result = counts(args.graph_dir, args.language)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    for lang, c in result.items():
        rest = ", ".join(f"{k} {v}" for k, v in c.items() if k != "total")
        print(f"{lang}: {c.get('dead', 0)} of {c['total']} dead ({rest})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
