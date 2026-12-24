"""TypeScript and JavaScript: the TS walker, parser and import resolver, plus the in-body call tracer
(pipeline/languages/ts_calls.py: binding table, export table, declared-type receivers)."""

from __future__ import annotations

from pipeline.languages.base import BaseLanguagePlugin
from pipeline.ts_file_walker import _TS_EXTENSIONS


class TypeScriptPlugin(BaseLanguagePlugin):
    id = "typescript"
    display_name = "TypeScript / JavaScript"
    extensions = frozenset(_TS_EXTENSIONS)
    # L3: calls inside function bodies are traced (ts_calls.py). Against the TypeScript compiler on TanStack query
    # v5.62.0: fn->fn recall 0.978 at precision 1.000 (decisions/0050).
    maturity = "L3"
    grammar_module = "tree_sitter_typescript"
    quick_update = True
    import_statements = frozenset({"import_statement"})
    member_names = frozenset({"property_identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern"})

    def grammar_function(self, ending: str) -> str:
        from pipeline.ts_parser import _TS_GRAMMAR_EXTENSIONS

        return "language_typescript" if ending in _TS_GRAMMAR_EXTENSIONS else "language_tsx"

    def runs_through_its_class(self, method: str) -> bool:
        return method == "constructor"  # https://tc39.es/ecma262/#sec-static-semantics-constructormethod

    def owns(self, rel_path: str) -> bool:
        from pipeline.fingerprint import _is_ts_source

        return _is_ts_source(rel_path)

    def tree(self, path, source):
        from pipeline.ts_parser import tree_of

        return tree_of(path, source)

    def walk(self, ctx):
        from pipeline.ts_file_walker import walk_ts_repo

        ctx.log("Walking Frontend repository...")
        walked = walk_ts_repo(ctx.root, **ctx.walk_kwargs())
        ctx.log(f"Found {walked.node_count} Frontend files/folders")
        return walked

    def parse(self, graph, symtab, ctx):
        from pipeline.ts_parser import parse_ts_repo

        ctx.log("Parsing TypeScript files...")
        graph, own = parse_ts_repo(graph, ctx.root)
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
