"""List Java method candidates for the deletion oracle without enabling production classification.

    python -m eval.dead.polyglot.java_methods --repo ./shop

The output is one JSON claim per candidate. Only compiler and test checks can validate a deletion.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from code_intel.constants import NodeKind
from eval.dead.polyglot.declarations import Claim
from eval.dead.polyglot.java_roots import apply_roots
from pipeline.dead_code import detect_dead_code
from pipeline.file_walker import walk_repo
from pipeline.languages.base import RepoCtx
from pipeline.languages.java import JavaPlugin
from pipeline.scan import tracked_files
from pipeline.symbol_table import SymbolTable


def method_claims(repo: Path) -> list[Claim]:
    """Classify tracked Java methods in a fresh, repository-local graph."""
    root = repo.resolve()
    files = tracked_files(root)
    plugin = JavaPlugin()
    ctx = RepoCtx(root.name, root)
    graph = walk_repo(root, files=files, extensions=plugin.extensions, names=frozenset())
    symbols = SymbolTable()
    plugin.parse(graph, symbols, ctx)
    plugin.resolve_imports(graph, symbols, ctx)
    plugin.trace_calls(graph, symbols, ctx)
    apply_roots(graph, root, files, index=plugin._index)
    detect_dead_code(graph, root)
    claims = []
    for node in graph.iter_nodes():
        meta = node.metadata or {}
        if node.kind == NodeKind.METHOD and not node.is_test and meta.get("dead_status") == "dead":
            claims.append(Claim(node.file_path, meta.get("name_line", node.start_line), node.name))
    return sorted(claims)


def main(argv: list[str] | None = None) -> None:
    """Write sorted source locations, keeping overloads on separate lines distinct."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    args = parser.parse_args(argv)
    for claim in method_claims(args.repo):
        print(json.dumps(asdict(claim)))


if __name__ == "__main__":
    main()
