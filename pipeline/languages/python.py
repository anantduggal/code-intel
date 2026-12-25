"""Python: an adapter over the existing parser, import resolver and call tracer."""

from __future__ import annotations

from types import MappingProxyType

from pipeline.languages.base import BaseLanguagePlugin


class PythonPlugin(BaseLanguagePlugin):
    id = "python"
    display_name = "Python"
    extensions = frozenset({".py"})
    programs = MappingProxyType(dict.fromkeys(("python", "pypy", "platform-python"), ".py"))  # the last one is the system's own of Red Hat
    maturity = "L4"
    grammar_module = "tree_sitter_python"
    quick_update = True
    import_statements = frozenset({"import_statement", "import_from_statement"})

    def runs_through_its_class(self, method: str) -> bool:
        # https://docs.python.org/3/reference/lexical_analysis.html#reserved-classes-of-identifiers: the interpreter's own names
        return method.startswith("__") and method.endswith("__")

    def parse(self, graph, symtab, ctx):
        from pipeline.parser import parse_repo

        ctx.log("Parsing Python files...")
        graph, own = parse_repo(graph, ctx.root)
        symtab.merge(own)
        ctx.log(f"Parsed {graph.node_count} nodes")
        return graph

    def resolve_imports(self, graph, symtab, ctx):
        from pipeline.import_resolver import resolve_imports

        ctx.log("Resolving imports...")
        return resolve_imports(graph, symtab, ctx.root, files=ctx.walk_kwargs().get("files"))

    def ask_checker(self, graph, ctx, files=None):
        from pipeline.languages.python_checker import ask, ask_project

        ctx.log("Asking pyrefly...")
        return ask_project(graph, ctx.root, ctx.said.get(self.id)) if files is None else ask(ctx.root, files)

    def trace_calls(self, graph, symtab, ctx):
        from pipeline.call_tracer import trace_calls
        from pipeline.references import collect_name_reads

        ctx.log("Tracing calls...")
        graph = trace_calls(graph, symtab, ctx.root, answers=ctx.answers)
        if ctx.answers is not None:
            from pipeline.py_fields import add_fields

            add_fields(graph, ctx.root, ctx.answers, ctx.answers.digests)
        # Names each file reads (dead code demotes a symbol whose name is read to "suspected")
        return collect_name_reads(graph, ctx.root)
