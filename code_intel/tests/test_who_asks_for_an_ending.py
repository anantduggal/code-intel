"""What a file is written in is asked at one place (pipeline/languages/of_file.py): a program without an ending is Python or JavaScript, too.
Who asks a path for ``.py`` or ``.js`` means something else, and says here what."""

import ast
from collections.abc import Collection
from pathlib import Path

import pytest

import code_intel
import pipeline

ROOTS = [Path(pipeline.__file__).parent, Path(code_intel.__file__).parent]
ENDINGS = {".py", ".pyi"}
TS_ENDINGS = {".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"}
LISTS = {"PYTHON_EXTENSIONS"}
TS_LISTS = {"_TS_EXTENSIONS", "TS_ONLY_EXTENSIONS", "JS_EXTENSIONS", "_TS_GRAMMAR_EXTENSIONS", "THROUGH_ITS_OWNER", "extensions"}
TS_QUESTIONS = {"is_ts_path", "_is_ts_source"}  # of a path alone
BY_NAME = "what an import can name: a file without an ending is no module"
MODULE = "makes the name of a module from a path, or the path from its name"
OF_A_LANGUAGE = "a table by ending: who asks it gives the ending of the program's language (as_written, as_text_says)"
OWN = "a language whose programs all have an ending"
COLLECTED = "what pytest and unittest collect: files with the ending, and no others"
WRITTEN = "a word in a text, no file"
IS_ASKED = "asks for the program, too"
OF_SYMBOLS = "of files that have symbols in the graph: one without an ending is a program"
WHY = {
    "pipeline/languages/of_file.py:is_python_text": "the place itself",
    "pipeline/source.py:source_utf8": "a coding cookie is read in Python source and stubs, and the first line can name Python without an ending",
    "code_intel/review/sources.py:is_python": IS_ASKED,
    "code_intel/review/file_values.py:file_values": IS_ASKED,
    "code_intel/review/config_keys.py:file_type": "of a path alone; who has the revision asks it first",
    "code_intel/review/anchor.py:__init__": IS_ASKED,
    "code_intel/review/llm.py:_python_lines": IS_ASKED,
    "code_intel/review/kept_answer.py:_version": "hashes the files shipped with code-intel itself, by their file extensions",
    "code_intel/skills/source.py:view_of": IS_ASKED,
    "code_intel/synthesis/module_docs.py:module_doc": IS_ASKED,
    "code_intel/intent/comment_extractor.py:take_back_hidden": "of the files whose comments are uploaded, and these have the ending",
    "pipeline/coupling.py:parse_log": IS_ASKED,
    "pipeline/fingerprint.py:_is_python_source": IS_ASKED,
    "code_intel/advanced/tests_for.py:referrers": OF_SYMBOLS,
    "code_intel/dispatch.py:_PYTHON": OF_SYMBOLS,
    "code_intel/advanced/tests_for.py:run_commands": COLLECTED,
    "code_intel/advanced/tests_for.py:commands_for_files": COLLECTED,
    "code_intel/advanced/tests_for.py:_cases": COLLECTED,
    "code_intel/pr/report.py:build_report": COLLECTED,
    "code_intel/pr/python_tests.py:discovers": COLLECTED,
    "code_intel/advanced/tests_for.py:runner_id": COLLECTED,
    "code_intel/pr/property_values.py:_imported": BY_NAME,
    "code_intel/pr/report.py:_edited_tests": COLLECTED,
    "code_intel/contextpack/plan.py:_plan_commands": COLLECTED,
    "code_intel/review/describe.py:_full_name": COLLECTED,
    "code_intel/mcp/code.py:_parsed_again": OF_SYMBOLS,
    "code_intel/mcp/tools/impact_answer.py:_is_case": OF_SYMBOLS,
    "code_intel/synthesis/assembler.py:_python_symbols": OF_SYMBOLS,
    "code_intel/review/data_sites.py:internal_names": BY_NAME,
    "code_intel/review/libraries.py:own_names": BY_NAME,
    "code_intel/review/package_contracts.py:top_modules": BY_NAME,
    "code_intel/review/py_names.py:_note": "a stub: ``price: float`` gives the name there, and in a program none",
    "code_intel/review/removed_uses.py:_other_form": BY_NAME,
    "code_intel/review/ways/relying.py:_is_code": "a stub has no symbols in the graph: what it no longer says, the code beside it can have",
    "code_intel/review/ways/relying.py:said_elsewhere": BY_NAME,
    "pipeline/_call_tracing/indices.py:_build_name_to_nodes_index": BY_NAME,
    "pipeline/dead_code.py:_api_module": BY_NAME,
    "pipeline/dead_code.py:_module_names_for_file": BY_NAME,
    "pipeline/frameworks/context.py:_py_modules": BY_NAME,
    "pipeline/import_resolver.py:_build_file_index": BY_NAME,
    "pipeline/import_resolver.py:_build_root_packages": BY_NAME,
    "pipeline/import_resolver.py:_first_paths": BY_NAME,
    "pipeline/module_effects.py:__init__": BY_NAME,
    "pipeline/module_roots.py:repo_tops": BY_NAME,
    "pipeline/name_cascade.py:module_names": BY_NAME,
    "pipeline/overrides.py:_module_files": BY_NAME,
    "code_intel/review/describe.py:_tests_of": WRITTEN,
    "code_intel/review/describe.py:check_description": WRITTEN,
    "code_intel/review/listed.py:target": WRITTEN,
    "pipeline/launchers.py:_commands": WRITTEN,
    "pipeline/launchers.py:_launcher_script": WRITTEN,
    "pipeline/launchers.py:_python_script": WRITTEN,
    "code_intel/advanced/spans.py:_SOURCE_EXTS": IS_ASKED,
    "code_intel/advanced/why.py:_HASH_COMMENT": OF_A_LANGUAGE,
    "code_intel/constants.py:PYTHON_EXTENSIONS": "the endings themselves",
    "code_intel/contextpack/plan.py:_django_label": MODULE,
    "code_intel/explorer/looked_at.py:looked_at": IS_ASKED,
    "code_intel/freshness/refresh.py:is_of": IS_ASKED,
    "code_intel/review/link_order.py:of": OWN,
    "code_intel/freshness/unreadable.py:_unreadable_at": IS_ASKED,
    "code_intel/mcp/code.py:_fault": OF_A_LANGUAGE,
    "code_intel/mcp/code.py:_reader": OF_A_LANGUAGE,
    "code_intel/mcp/tools/dead_code.py:LANGUAGE_OF_SUFFIX": "_is_in, which asks it, asks the node, too",
    "code_intel/qa/test_runs.py:run_tests": "the name of a new file",
    "code_intel/review/blast.py:_name": MODULE,
    "code_intel/review/checks.py:check_removed_references": OF_A_LANGUAGE,
    "code_intel/review/checks.py:module_file": BY_NAME,
    "code_intel/review/class_fields.py:_language": OF_A_LANGUAGE,
    "code_intel/review/contract_changes.py:_function": IS_ASKED,
    "code_intel/review/data_sites.py:_grep": IS_ASKED,
    "code_intel/review/describe.py:_covered": MODULE,
    "code_intel/review/describe.py:_resolve": WRITTEN,
    "code_intel/review/listed.py:module_file": BY_NAME,
    "code_intel/review/package_contracts.py:_module_file": BY_NAME,
    "code_intel/review/py_names.py:_is_of_another": MODULE,
    "code_intel/review/refresh.py:_inputs": IS_ASKED,
    "code_intel/review/removed_uses.py:_name_verdict": MODULE,
    "code_intel/review/removed_uses.py:_folder_of": MODULE,
    "code_intel/review/removed_uses.py:_finds_both": MODULE,
    "code_intel/review/removed_uses.py:_who_can_take": BY_NAME,
    "code_intel/review/removed_uses.py:asks_who_uses": BY_NAME,
    "code_intel/review/removed_uses.py:passed_on": BY_NAME,
    "code_intel/review/removed_uses.py:_submodule": BY_NAME,
    "code_intel/review/removed_uses.py:_read_names": IS_ASKED,
    "code_intel/review/snapshot.py:_code_version": "the files of code-intel itself",
    "code_intel/review/verify.py:__init__": MODULE,
    "code_intel/scip/overlay.py:_LANGUAGES": "what the indexers of other tools read: files with an ending",
    "code_intel/scip/overlay.py:_PYTHON": "what the indexers of other tools read: files with an ending",
    "code_intel/skills/sites.py:_parsed_extensions": IS_ASKED,
    "code_intel/freshness/unreadable.py:keep_texts": IS_ASKED,
    "code_intel/mcp/tools/detect_changes.py:_GRAPH_EXTENSIONS": IS_ASKED,
    "code_intel/mcp/tools/explain.py:of": IS_ASKED,
    "code_intel/review/touched.py:source": IS_ASKED,
    "pipeline/build.py:walk_extensions": IS_ASKED,
    "pipeline/fingerprint.py:source_states": IS_ASKED,
    "code_intel/synthesis/module_docs.py:SOURCE_EXTENSIONS": IS_ASKED,
    "pipeline/_call_tracing/imports.py:_library_may_give": BY_NAME,
    "pipeline/_call_tracing/resolver_values.py:_submodule": BY_NAME,
    "pipeline/call_tracer.py:trace_calls": COLLECTED,
    "pipeline/py_fixtures.py:__init__": COLLECTED,
    "pipeline/dead_code.py:_verify_router_mounts": MODULE,
    "pipeline/file_walker.py:DEFAULT_EXTENSIONS": IS_ASKED,
    "pipeline/fingerprint.py:reads_it": IS_ASKED,
    "pipeline/frameworks/context.py:_EXT_LANG": OF_A_LANGUAGE,
    "pipeline/frameworks/context.py:uses_package": BY_NAME,
    "pipeline/frameworks/settings_paths.py:_module": BY_NAME,
    "pipeline/import_resolver.py:_file_to_module": MODULE,
    "pipeline/import_resolver.py:_package_holders": MODULE,
    "pipeline/import_resolver.py:_resolve_relative_import": MODULE,
    "pipeline/import_resolver.py:_stub_binds": BY_NAME,
    "pipeline/import_resolver.py:places": BY_NAME,
    "pipeline/languages/go.py:parse": OWN,
    "pipeline/languages/java.py:parse": OWN,
    "pipeline/languages/kotlin.py:parse": OWN,
    "pipeline/languages/rust.py:parse": OWN,
    "pipeline/languages/of_file.py:is_python": "the place itself",
    "pipeline/languages/python.py:extensions": "the ending itself",
    "pipeline/languages/python.py:programs": "what the programs say is the same as",
    "pipeline/languages/python_checker.py:_is_taken": MODULE,
    "pipeline/languages/python_checker.py:file": BY_NAME,
    "pipeline/package_names.py:read_named": MODULE,
    "code_intel/freshness/refresh.py:python_settings_changed": BY_NAME,
    "code_intel/freshness/current.py:settings_that_move": BY_NAME,
    "pipeline/parser.py:_file_to_module": MODULE,
    "pipeline/unseen_uses.py:_python_files": BY_NAME,
    "pipeline/unused_imports.py:_python_files": IS_ASKED,
    "pipeline/unseen_uses.py:_stands_in": BY_NAME,
    "code_intel/skills/source.py:parse": "view_of, which asks it, has asked the text",
}


ADDED = "the endings that an import leaves out; a program is found by its whole name before, where the language does so (by_whole_name)"
RESOLVED = "how an import is written: a file without an ending is found by its whole name before"
TS_WHY = {
    "code_intel/review/ts_declarations.py:_file": "a JavaScript package entry can have a TypeScript declaration beside it",
    "pipeline/ts_file_walker.py:is_ts": "the place itself",
    "pipeline/ts_file_walker.py:is_ts_path": "the place itself, for a path alone",
    "pipeline/ts_file_walker.py:source_files": IS_ASKED,
    "pipeline/ts_file_walker.py:_is_declaration": "a file of types alone is known by its ending, and none runs",
    "pipeline/ts_file_walker.py:_MINIFIED_SUFFIXES": "source_files, which asks it, has the programs, too",
    "pipeline/ts_file_walker.py:TS_ONLY_EXTENSIONS": "the endings themselves",
    "pipeline/ts_file_walker.py:JS_EXTENSIONS": "the endings themselves",
    "pipeline/ts_file_walker.py:_TS_EXTENSIONS": "the endings themselves",
    "pipeline/ts_parser.py:_TS_GRAMMAR_EXTENSIONS": "the endings themselves",
    "pipeline/ts_parser.py:parse_file": IS_ASKED,
    "pipeline/ts_parser.py:language_of": OF_A_LANGUAGE,
    "pipeline/languages/typescript.py:extensions": "the endings themselves",
    "pipeline/languages/typescript.py:grammar_function": OF_A_LANGUAGE,
    "pipeline/languages/typescript.py:owns": "of a path alone; who has the file asks its first line, too",
    "pipeline/languages/typescript.py:programs": "what the programs say is the same as",
    "pipeline/fingerprint.py:_is_ts_source": IS_ASKED,
    "pipeline/fingerprint.py:changed_since_build": IS_ASKED,
    "pipeline/fingerprint.py:is_ts": IS_ASKED,
    "pipeline/fingerprint.py:reads_it": IS_ASKED,
    "pipeline/ts_modules.py:_COMPILED": ADDED,
    "pipeline/ts_modules.py:_SOURCE": ADDED,
    "pipeline/ts_modules.py:_statement_loads": IS_ASKED,
    "pipeline/tsconfig.py:_JAVASCRIPT": "what TypeScript compiles: files with an ending",
    "pipeline/ts_modules.py:by_whole_name": IS_ASKED,
    "pipeline/frameworks/context.py:ts_module_file": RESOLVED,
    "pipeline/frameworks/context.py:_EXT_LANG": OF_A_LANGUAGE,
    "pipeline/frameworks/context.py:_TS_PLAIN": IS_ASKED,
    "pipeline/frameworks/ts_next.py:_PAGE_EXT": "the pages of Next.js, which it knows by their ending",
    "pipeline/handed_over.py:_compiled": RESOLVED,
    "pipeline/handed_over.py:is_module": IS_ASKED,
    "code_intel/review/file_values.py:file_values": IS_ASKED,
    "code_intel/pr/change_impact.py:change_of": BY_NAME,
    "code_intel/review/parameters.py:TS": OF_A_LANGUAGE,
    "code_intel/review/parameters.py:JS": OF_A_LANGUAGE,
    "code_intel/pr/verdict.py:_has": OWN,
    "code_intel/pr/verdict.py:_still_sees": OWN,
    "code_intel/pr/verdict.py:_of_runs": OWN,
    "code_intel/pr/verdict.py:_has_new_type_part": OWN,
    "code_intel/pr/verdict.py:added_parts_break_at": OWN,
    "pipeline/languages/go.py:parse": OWN,
    "pipeline/languages/java.py:parse": OWN,
    "pipeline/languages/kotlin.py:parse": OWN,
    "pipeline/languages/rust.py:parse": OWN,
    "code_intel/advanced/js_runner.py:_copied_outputs": "the program of a build step, as a script names it; another one is not read, and the command stays",
    "code_intel/advanced/js_runner.py:_typescript_output": "what TypeScript compiles: files with an ending",
    "code_intel/advanced/spans.py:_SOURCE_EXTS": IS_ASKED,
    "code_intel/advanced/tests_for.py:_JS_EXTS": "what the runners of tests collect: files with an ending",
    "code_intel/explorer/looked_at.py:looked_at": IS_ASKED,
    "code_intel/freshness/refresh.py:is_of": IS_ASKED,
    "code_intel/freshness/refresh.py:decides_links": "a module that came or went; a program of which a setting asks is in the settings",
    "code_intel/review/link_order.py:of": "of the languages that an update does whole, whose files all have an ending",
    "code_intel/dispatch.py:_FITS_BY_SHAPE": IS_ASKED,
    "code_intel/mcp/tools/callers.py:_decorated": IS_ASKED,
    "code_intel/skills/grammar.py:under_a_decorator": OF_A_LANGUAGE,
    "code_intel/skills/source.py:_DOLLAR_IN_A_NAME": "the search in a whole text asks it; of one line alone, a program has the words of any other text",
    "pipeline/ts_file_walker.py:has_source": IS_ASKED,
    "code_intel/freshness/unreadable.py:_unreadable_at": IS_ASKED,
    "code_intel/mcp/code.py:_reader": OF_A_LANGUAGE,
    "code_intel/mcp/tools/dead_code.py:LANGUAGE_OF_SUFFIX": "_is_in, which asks it, asks the node, too",
    "code_intel/review/class_fields.py:_language": OF_A_LANGUAGE,
    "code_intel/review/engine.py:_has_non_python_code": IS_ASKED,
    "code_intel/review/own_code.py:quiet_lines": IS_ASKED,
    "code_intel/review/refresh.py:_inputs": IS_ASKED,
    "code_intel/review/ts_names.py:extensions": "reads, which asks it, asks the text, too",
    "code_intel/review/written.py:_grammar": OF_A_LANGUAGE,
    "code_intel/scip/overlay.py:_LANGUAGES": "what the indexers of other tools read: files with an ending",
    "code_intel/scip/overlay.py:_JAVASCRIPT": "what the indexers of other tools read: files with an ending",
    "code_intel/scip/overlay.py:_TYPESCRIPT": "what the indexers of other tools read: files with an ending",
    "code_intel/skills/grammar.py:THROUGH_ITS_OWNER": OF_A_LANGUAGE,
    "code_intel/mcp/tools/detect_changes.py:_in_scope": IS_ASKED,
    "code_intel/review/removed_uses.py:_use_verdicts": IS_ASKED,
    "code_intel/review/removed_uses.py:_read_names": IS_ASKED,
    "code_intel/review/removed_uses.py:_was_typescript": IS_ASKED,
    "code_intel/review/ts_names.py:reads": IS_ASKED,
    "code_intel/review/ts_names.py:_declaration_offers": RESOLVED,
    "code_intel/review/written.py:language_of": OF_A_LANGUAGE,
    "code_intel/review/ts_types.py:__init__": "a program without an ending is JavaScript, which declares no type",
    "pipeline/file_walker.py:is_walked": "of a path alone; walk_repo and source_states ask for the program, too",
    "pipeline/file_walker.py:walk_repo": IS_ASKED,
    "pipeline/fingerprint.py:source_states": IS_ASKED,
    "pipeline/languages/__init__.py:code_that_can_use": OF_A_LANGUAGE,
    "pipeline/languages/__init__.py:runs_through_its_class": OF_A_LANGUAGE,
    "pipeline/languages/base.py:owns": "of a path alone; who has the file asks its first line, too",
    "pipeline/languages/cfamily.py:owns": OWN,
    "pipeline/languages/grammars.py:_grammar": OF_A_LANGUAGE,
    "pipeline/languages/rust_calls.py:_function_impls": "traits that extend a type, no endings",
    "code_intel/skills/grammar.py:stands_at": OF_A_LANGUAGE,
    "code_intel/skills/sites.py:_classify": IS_ASKED,
    "code_intel/skills/sites.py:_in_typescript": IS_ASKED,
    "code_intel/skills/source.py:_IMPORTS_FROM": OF_A_LANGUAGE,
    "code_intel/skills/source.py:home": IS_ASKED,
    "code_intel/skills/source.py:_SLASH_COMMENTS": OF_A_LANGUAGE,
    "code_intel/skills/sites.py:_is_title": IS_ASKED,
    "code_intel/synthesis/module_docs.py:SOURCE_EXTENSIONS": IS_ASKED,
}


def _asks(
    tree: ast.AST, endings: Collection[str] = ENDINGS, lists: Collection[str] = LISTS, questions: Collection[str] = ("all_extensions",)
) -> list[tuple[ast.AST, str]]:
    """Each place that names one of these endings, or asks a plug-in whether a path is its own, with the function that it stands in, or the
    name at the top of the file that it is given to. A list of the endings of all languages has them, too."""
    found, todo = [], [(tree, "")]
    while todo:
        node, inside = todo.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            inside = node.name
        elif isinstance(node, ast.Assign | ast.AnnAssign) and not inside:
            inside = ast.unparse(node.targets[0] if isinstance(node, ast.Assign) else node.target)
        named = (
            isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.removeprefix("**/").removeprefix("*") in endings
        )
        listed = isinstance(node, ast.Name) and node.id in lists and isinstance(node.ctx, ast.Load)
        owned = isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "owns"
        any_language = isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in questions
        of_a_plugin = isinstance(node, ast.Compare) and any(isinstance(at, ast.Attribute) and at.attr in lists for at in node.comparators)
        if named or listed or owned or any_language or of_a_plugin:
            found.append((node, inside))
        todo += [(child, inside) for child in ast.iter_child_nodes(node)]
    return found


@pytest.mark.parametrize(
    ("why", "what"), [(WHY, ()), (TS_WHY, (TS_ENDINGS, TS_LISTS, TS_QUESTIONS))], ids=["Python", "TypeScript and JavaScript"]
)
def test_only_these_ask_a_path_for_its_ending(why: dict[str, str], what: tuple[Collection[str], ...]) -> None:
    asked = set()
    for root in ROOTS:
        for file in sorted(root.rglob("*.py")):
            if "tests" not in file.relative_to(root).parts:
                name = file.relative_to(root.parent).as_posix()
                asked |= {f"{name}:{inside}" for _, inside in _asks(ast.parse(file.read_text(encoding="utf-8")), *what)}
    assert asked == why.keys()


def test_the_guard_sees_each_way_to_ask() -> None:
    ways = [
        'p.endswith(".py")',
        'p.endswith((".rs", ".py"))',
        "p.endswith(PYTHON_EXTENSIONS)",
        'Path(p).suffix == ".py"',
        'suffix(p) in ("", ".py")',
        'extension == ".py"',
        'EXTENSIONS = {".ts", ".py"}',
        'lines_with(repo, sha, names, "*.py")',
        "plugin.owns(p)",
        "suffix(p) in all_extensions()",
    ]
    assert [len(_asks(ast.parse(way))) for way in ways] == [1] * len(ways)
    assert len(_asks(ast.parse("suffix(p) in plugin.extensions"), TS_ENDINGS, TS_LISTS)) == 1
    assert not _asks(ast.parse('p.endswith("__init__.py")'))
