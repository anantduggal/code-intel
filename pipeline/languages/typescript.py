"""TypeScript and JavaScript: the TS walker, parser and import resolver, plus the in-body call tracer
(pipeline/languages/ts_calls.py: binding table, export table, declared-type receivers)."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING

from pipeline.languages.base import BaseLanguagePlugin
from pipeline.ts_file_walker import _TS_EXTENSIONS

if TYPE_CHECKING:
    from collections.abc import Collection

    from tree_sitter import Node


class TypeScriptPlugin(BaseLanguagePlugin):
    id = "typescript"
    display_name = "TypeScript / JavaScript"
    extensions = frozenset(_TS_EXTENSIONS)
    # Node reads a file without an ending as it reads ``.js``, by the next package.json (nodejs.org/api/packages.html, "Syntax detection"), and
    # zx as ``.mjs`` (google.github.io/zx/cli, "No extensions"). The others are there to run TypeScript. ``nodejs`` is Debian's name.
    programs = MappingProxyType(
        {"node": ".js", "nodejs": ".js", "zx": ".mjs"}
        | dict.fromkeys(("deno", "bun", "tsx", "ts-node", "ts-node-cwd", "ts-node-esm", "ts-node-script", "ts-node-transpile-only"), ".ts")
    )
    # L3: calls inside function bodies are traced (ts_calls.py). Against the TypeScript compiler on TanStack query
    # v5.62.0: fn->fn recall 0.978 at precision 1.000 (decisions/0050).
    maturity = "L3"
    grammar_module = "tree_sitter_typescript"
    quick_update = True
    import_statements = frozenset({"import_statement"})

    def grammar_function(self, ending: str) -> str:
        from pipeline.ts_parser import _TS_GRAMMAR_EXTENSIONS

        return "language_typescript" if ending in _TS_GRAMMAR_EXTENSIONS else "language_tsx"

    def reads_a_key(self, name: Node) -> bool:
        from pipeline.languages.ts_objects import reads_a_key

        return reads_a_key(name)

    def says_a_key(self, name: Node, readers: Collection[str]) -> bool:
        from pipeline.languages.ts_objects import says_a_key

        return says_a_key(name, readers)

    def read_by_a_key(self, root: Node, line: int, name: str) -> frozenset[str]:
        from pipeline.languages.ts_objects import read_by_a_key

        return read_by_a_key(root, line, name)

    def runs_through_its_class(self, method: str) -> bool:
        return method == "constructor"  # https://tc39.es/ecma262/#sec-static-semantics-constructormethod

    def owns(self, rel_path: str) -> bool:
        from pipeline.fingerprint import _is_ts_source

        return _is_ts_source(rel_path)

    def tree(self, path, source):
        from pipeline.ts_parser import parse_file

        parsed = parse_file(path, source)
        return parsed.tree, parsed.source

    def walk(self, ctx):
        from pipeline.ts_file_walker import walk_ts_repo

        ctx.log("Walking Frontend repository...")
        walked = walk_ts_repo(ctx.root, **ctx.walk_kwargs())
        ctx.log(f"Found {walked.node_count} Frontend files/folders")
        return walked

    def parse(self, graph, symtab, ctx):
        from pipeline.ts_parser import parse_ts_repo

        ctx.log("Parsing TypeScript files...")
        graph, own = parse_ts_repo(graph, ctx.root, with_file_uses=ctx.with_file_uses)
        symtab.merge(own)
        ctx.log(f"Parsed {graph.node_count} total nodes (including TS)")
        return graph

    def resolve_imports(self, graph, symtab, ctx):
        from pipeline.ts_import_resolver import resolve_ts_imports

        ctx.log("Resolving TypeScript imports...")
        graph = resolve_ts_imports(graph, symtab, ctx.root)
        ctx.log(f"Resolved TS imports, {graph.edge_count} total edges")
        return graph

    def trace_calls(self, graph, symtab, ctx):
        from pipeline.languages.ts_calls import trace_ts_calls

        ctx.log("Tracing TypeScript calls...")
        stats = trace_ts_calls(graph, ctx.root)
        ctx.log(f"Traced {stats.get('edges', 0)} TS call edges")
        return graph
