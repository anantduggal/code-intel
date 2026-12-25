"""Parse Python files via tree-sitter, extract symbol nodes, build SymbolTable.

Pipeline stage: takes a KnowledgeGraph with File nodes, returns it enriched
with Function/Class/Method/Constant nodes and DEFINES edges.
"""

from __future__ import annotations

import functools
import re
from pathlib import Path
from typing import Any

import tree_sitter_python
from tree_sitter import Language, Parser, Tree

from code_intel.constants import TYPING_ONLY, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline import py_shown
from pipeline.languages.of_file import LANGUAGE, is_python
from pipeline.package_names import ProjectFolders, TestNames
from pipeline.parse_cache import cached_parse
from pipeline.py_declared_types import (
    class_attributes,
    name_text,
    names_set_by,
    other_names,
    return_annotation,
    scope_statements,
    typing_only_lines,
)
from pipeline.py_imports import bound_by_record, typing_name
from pipeline.py_recover import Gap, recovered
from pipeline.py_variables import set_at_top, variable_node
from pipeline.repo_files import noted
from pipeline.source import Places, read_source
from pipeline.symbol_table import SymbolTable

PY_LANGUAGE = Language(tree_sitter_python.language())

# Generated code patterns to skip silently (CONTEXT.md locked decision)
_SKIP_SUFFIXES = ("_pb2.py",)
_SKIP_PREFIXES = ("alembic/versions/",)

# ALL_CAPS constant name regex
_CONSTANT_RE = re.compile(r"^_?[A-Z][A-Z0-9_]+$")  # a private ``_LIMIT`` is a constant too

# Max lines for full body capture (CONTEXT.md: <=10 lines = full body)
_FULL_BODY_MAX_LINES = 10


def parse_repo(
    graph: KnowledgeGraph,
    repo_path: Path,
    changed_files: set[str] | None = None,
) -> tuple[KnowledgeGraph, SymbolTable]:
    """Parse all Python files in the graph and extract symbol nodes.

    Iterates over File nodes in the graph (created by walk_repo),
    parses each .py file via tree-sitter, extracts symbols,
    adds nodes + DEFINES edges to the graph, and builds the SymbolTable.

    Args:
        graph: KnowledgeGraph pre-populated with File/Folder nodes from Phase 2.
        repo_path: Absolute path to the repository root.
        changed_files: When provided, only parse files in this set (incremental mode).
            When None, parse all files (full build, backward compatible).

    Returns:
        Tuple of (enriched KnowledgeGraph, SymbolTable).
    """
    symbol_table = SymbolTable()
    parser = Parser(PY_LANGUAGE)

    projects = ProjectFolders(repo_path)
    for node in list(graph.iter_nodes()):  # snapshot: loop adds nodes
        if node.kind != NodeKind.FILE or not is_python(node):
            continue
        if changed_files is not None and node.file_path not in changed_files:
            continue

        file_path = node.file_path
        extracted = extract_file_symbols(repo_path, file_path, parser, projects)
        if extracted is None:
            if _is_unparsable(repo_path, file_path):
                noted().unparsed.add(repo_path / file_path)
            continue
        symbol_nodes, defines_edges, tree, gaps = extracted

        written_in = (node.metadata or {}).get(LANGUAGE)
        for sym_node in symbol_nodes:
            if written_in is not None:
                sym_node.metadata = {**(sym_node.metadata or {}), LANGUAGE: written_in}
            graph.add_node(sym_node)
            symbol_table.add(sym_node)
        for edge in defines_edges:
            graph.add_edge(edge)

        _note_file(node, _extract_import_metadata(tree, Places(read_source(repo_path / file_path))), gaps, py_shown.digest(tree))

    return graph, symbol_table


def _note_file(node: Node, py_imports: list[Any], gaps: tuple[Gap, ...], shown: list[str]) -> None:
    """Store on a File node its imports (read by import_resolver without re-reading the file), the statements
    read edited (``parse_gaps``: [first line, last line, how], :mod:`pipeline.py_recover`) and what it shows to other files."""
    notes: dict[str, Any] = {"shown": shown}
    if py_imports:
        notes["py_imports"] = py_imports
    if gaps:
        notes["parse_gaps"] = [[g.start, g.end, g.how] for g in gaps]
    if notes:
        if node.metadata is None:
            node.metadata = {}
        node.metadata.update(notes)


GENERATED = "generated"  # by path: _SKIP_SUFFIXES, _SKIP_PREFIXES
UNPARSABLE = "unparsable"  # a syntax error CPython reports too (pipeline.py_recover reads what only the grammar rejects)


def skip_reason(file_path: str, tree: Tree | None = None) -> str | None:
    """Why :func:`parse_repo` leaves a ``.py`` file out of the graph: ``GENERATED``, ``UNPARSABLE`` (given its
    *tree*), or None when the file is parsed. The one rule for both, so a review can say which changed files it
    could not read."""
    if _should_skip(file_path):
        return GENERATED
    if tree is not None and tree.root_node.has_error:
        return UNPARSABLE
    return None


def _is_unparsable(repo_path: Path, file_path: str) -> bool:
    try:
        return skip_reason(file_path, parse_tree(read_source(repo_path / file_path))) == UNPARSABLE
    except OSError:
        return False


def parse_tree(source: bytes) -> Tree:
    """*source* as :func:`parse_repo` parses it (cached by content)."""
    return cached_parse(Parser(PY_LANGUAGE), source)


def extract_file_symbols(
    repo_path: Path, file_path: str, parser: Parser | None = None, projects: ProjectFolders | None = None, *, broken: bool = False,
) -> tuple[list[Node], list[Edge], Tree, tuple[Gap, ...]] | None:
    """The symbol nodes and DEFINES edges a build extracts from one Python file, with its tree and the statements
    read edited because tree-sitter-python cannot parse them as written (:mod:`pipeline.py_recover`). None for a file
    the build skips (:func:`skip_reason`: generated code, or a syntax error CPython reports too) or cannot read.
    ``projects``: whose settings say what is a test; without them only the names of the files do.
    ``broken``: of a file with a syntax error what its tree still has, too."""
    if skip_reason(file_path) is not None:
        return None
    try:
        source = read_source(repo_path / file_path)
    except OSError:
        return None
    tree = cached_parse(parser or Parser(PY_LANGUAGE), source)
    if not broken and skip_reason(file_path, tree) is not None:
        return None
    is_test = _is_test_file(file_path)
    tests = projects.tests_of(file_path) if projects is not None and not is_test else None
    nodes, edges = _extract_symbols(tree, source, file_path, _file_to_module(file_path), is_test, tests)
    recovery = recovered(source)
    return nodes, edges, tree, recovery.gaps if recovery is not None else ()


def _should_skip(file_path: str) -> bool:
    """Check if a file should be skipped (generated code)."""
    for suffix in _SKIP_SUFFIXES:
        if file_path.endswith(suffix):
            return True
    for prefix in _SKIP_PREFIXES:
        if file_path.startswith(prefix):
            return True
    return False


def _is_test_file(file_path: str) -> bool:
    """Detect test file by path conventions."""
    parts = file_path.split("/")
    name = parts[-1] if parts else ""
    if name.startswith("test_") or name.endswith("_test.py"):
        return True
    return any(p in ("tests", "test") for p in parts[:-1])


def _file_to_module(file_path: str) -> str:
    """Convert file path to Python module path.

    'code_intel/constants.py' -> 'code_intel.constants'
    'code_intel/__init__.py'  -> 'code_intel'
    """
    p = file_path.removesuffix(".py")
    if p.endswith("/__init__"):
        p = p.removesuffix("/__init__")
    return p.replace("/", ".")


def _qualified_name(module_path: str, *parts: str) -> str:
    """Build qualified name: module.path:Class.method"""
    return f"{module_path}:{'.'.join(parts)}"


def _is_collected(statement: Any, tests: TestNames) -> bool:
    """Whether pytest takes a function or class of a module for a test."""
    node = statement.child_by_field_name("definition") if statement.type == "decorated_definition" else statement
    if node is None or node.type not in ("function_definition", "class_definition"):
        return False
    name = name_text(node.child_by_field_name("name"))
    if node.type == "function_definition":
        return tests.function(name)
    bases = node.child_by_field_name("superclasses")
    return tests.class_(name, map(name_text, bases.named_children) if bases is not None else ())


def _extract_symbols(
    tree: Tree,
    source: bytes,
    file_path: str,
    module_path: str,
    is_test: bool,
    tests: TestNames | None = None,
) -> tuple[list[Node], list[Edge]]:
    """Extract all symbol nodes and DEFINES edges from a parsed tree. ``tests``: what is a test in a file whose name does not say so."""
    if tests is not None and tests.whole_file:
        is_test, tests = any(_is_collected(statement, tests) for statement, _ in scope_statements(tree.root_node)), None
    nodes: list[Node] = []
    edges: list[Edge] = []
    file_node_id = f"{file_path}:{Path(file_path).name}:File"
    constants: dict[str, Node] = {}
    imports = functools.cache(lambda: _extract_import_metadata(tree, Places(source)))
    others, imported = other_names(tree.root_node, lambda written: typing_name(imports(), written))

    for child, top_level in scope_statements(tree.root_node):
        actual = child
        decorators: list[str] = []

        if child.type == "decorated_definition":
            decorators = _extract_decorators(child)
            actual_node = child.child_by_field_name("definition")
            if actual_node is None:
                continue
            actual = actual_node

        if actual.type == "function_definition":
            test = is_test or (tests is not None and _is_collected(actual, tests))
            func_node = _build_function_node(actual, source, file_path, module_path, decorators, test)
            nodes.append(func_node)
            edges.append(Edge(source_id=file_node_id, target_id=func_node.id, type=EdgeType.DEFINES))
            _add_nested_symbols(actual, func_node, source, file_path, module_path, test, nodes, edges)

        elif actual.type == "class_definition":
            test = is_test or (tests is not None and _is_collected(actual, tests))
            cls_node, methods, method_edges = _build_class_node(actual, source, file_path, module_path, decorators, test)
            nodes.append(cls_node)
            edges.append(Edge(source_id=file_node_id, target_id=cls_node.id, type=EdgeType.DEFINES))
            nodes.extend(methods)
            edges.extend(method_edges)

        elif actual.type in ("expression_statement", "type_alias_statement"):
            for name, stored in names_set_by(actual):
                capitals = top_level and _CONSTANT_RE.match(name) is not None
                if capitals or (name in others and (top_level or name not in constants)):
                    marks = _marks(name in others, name in imported, capitals)
                    constants[name] = _constant(name, actual, stored, marks, source, file_path, module_path, is_test)

    for name, statement in imported.items():
        if name not in constants:  # a ``for`` binds it again, or a function: no statement that sets it to a value
            marks = _marks(True, True, capitals=False)
            constants[name] = _constant(name, statement, statement, marks, source, file_path, module_path, is_test)
    nodes.extend(constants.values())
    edges.extend(Edge(source_id=file_node_id, target_id=const.id, type=EdgeType.DEFINES) for const in constants.values())

    if b"TYPE_CHECKING" in source:
        _mark_typing_only(nodes, typing_only_lines(tree.root_node))

    # The same def in two branches (``if WIN: def getchar() ... else: def getchar()``) is one symbol: keep the
    # last definition, as the graph's node store would, and one DEFINES edge per (owner, symbol).
    by_id = {n.id: n for n in nodes}
    for name, statement in set_at_top(tree.root_node).items():
        if not any(f"{file_path}:{name}:{kind}" in by_id for kind in (NodeKind.FUNCTION, NodeKind.CLASS, NodeKind.CONSTANT)):
            variable = variable_node(name, statement, file_path, _qualified_name(module_path, name), is_test)
            by_id[variable.id] = variable  # no DEFINES edge: `ASIDE_KINDS`
    seen_edges: set[tuple[str, str]] = set()
    unique_edges = []
    for e in edges:
        if (e.source_id, e.target_id) not in seen_edges:
            seen_edges.add((e.source_id, e.target_id))
            unique_edges.append(e)
    return list(by_id.values()), unique_edges


def _mark_typing_only(nodes: list[Node], lines: list[range]) -> None:
    """Mark the methods that Python never has, as each definition of them is for type checkers alone."""
    apart = [any(node.start_line in part for part in lines) for node in nodes]
    there = {node.id for node, only in zip(nodes, apart, strict=True) if not only}
    for node in nodes:
        if node.kind == NodeKind.METHOD and node.id not in there:
            node.metadata = {**(node.metadata or {}), TYPING_ONLY: True}


def _add_nested_symbols(
    func_ts: Any, owner: Node, source: bytes, file_path: str, module_path: str, is_test: bool,
    nodes: list[Node], edges: list[Edge],
) -> None:
    """Defs inside ``func_ts``'s body become Function nodes ``<owner qual>.<name>``, defined by the owner, and
    classes Class nodes the same way, with their methods.

    Why: their calls used to be credited to the outer def, so impact on a callee named the outer function
    (agent A/B: impact(format_context_for_llm) answered register_synthesize_tool, not its nested tool function;
    the impact-task F1 fell 0.94 -> 0.84 vs grep). 4-8 % of defs are nested (click 39, rich 54, django 354,
    code-intel 80, eval/count_nested.py). ``nested_in`` marks them: they are not module-scope names, so name
    indexes skip them, and the owner's DEFINES edge is what keeps a returned or registered closure alive.
    A class's methods used to lose their calls to the def as well (click's test-local ``CustomFormatter`` and
    rich's ``AsciiConsole(Console)``: 4 of the 12 callers the compiler oracle found and we missed).
    """
    body = func_ts.child_by_field_name("body")
    stack = list(body.children) if body is not None else []
    while stack:
        node = stack.pop()
        decorators: list[str] = []
        actual = node
        if node.type == "decorated_definition":
            decorators = _extract_decorators(node)
            actual = node.child_by_field_name("definition")
            if actual is None:
                continue
        if actual.type == "function_definition":
            _add_nested_def(actual, owner, decorators, source, file_path, module_path, is_test, nodes, edges)
        elif actual.type == "class_definition":
            _add_nested_class(actual, owner, decorators, source, file_path, module_path, is_test, nodes, edges)
        elif actual.type != "lambda":
            stack.extend(node.children)


def _add_nested_def(
    func_ts: Any, owner: Node, decorators: list[str], source: bytes, file_path: str, module_path: str, is_test: bool,
    nodes: list[Node], edges: list[Edge],
) -> None:
    """The Function node ``<owner qual>.<name>`` of a def nested in ``owner``, then the symbols nested in it."""
    if func_ts.child_by_field_name("name") is None:
        return
    inner = _build_function_node(func_ts, source, file_path, module_path, decorators, is_test)
    qual = f"{owner.id.rsplit(':', 2)[1]}.{inner.name}"
    inner.id = f"{file_path}:{qual}:{NodeKind.FUNCTION}"
    inner.qualified_name = _qualified_name(module_path, qual)
    inner.metadata = {**(inner.metadata or {}), "nested_in": owner.id}
    nodes.append(inner)
    edges.append(Edge(source_id=owner.id, target_id=inner.id, type=EdgeType.DEFINES))
    _add_nested_symbols(func_ts, inner, source, file_path, module_path, is_test, nodes, edges)


def _add_nested_class(
    cls_ts: Any, owner: Node, decorators: list[str], source: bytes, file_path: str, module_path: str, is_test: bool,
    nodes: list[Node], edges: list[Edge],
) -> None:
    """The Class node ``<owner qual>.<name>`` of a class nested in ``owner``, with its methods and their nested
    symbols, as ``_build_class_node`` builds a module class's."""
    cls, members, member_edges = _build_class_node(
        cls_ts, source, file_path, module_path, decorators, is_test, class_prefix=f"{owner.id.rsplit(':', 2)[1]}.",
    )
    cls.metadata = {**(cls.metadata or {}), "nested_in": owner.id}
    nodes.extend((cls, *members))
    edges.append(Edge(source_id=owner.id, target_id=cls.id, type=EdgeType.DEFINES))
    edges.extend(member_edges)


def _extract_decorators(decorated_node: Any) -> list[str]:
    """The text of each decorator of a decorated_definition node, without a comment behind it, which the parser takes to it."""
    decorators = []
    for child in decorated_node.children:
        if child.type == "decorator":
            end = next((part.start_byte for part in child.children if part.type == "comment"), child.end_byte)
            decorators.append(child.text[: end - child.start_byte].decode("utf-8", errors="replace").rstrip())
    return decorators


def _function_facts(func_node: Any) -> dict[str, Any] | None:
    """Declared facts the call tracer types receivers with (``x = f()`` takes f's return type)."""
    ret = return_annotation(func_node)
    return {"return_type": ret} if ret else None


def _build_function_node(
    func_node: Any,
    source: bytes,
    file_path: str,
    module_path: str,
    decorators: list[str],
    is_test: bool,
) -> Node:
    """Build a Function node from a tree-sitter function_definition."""
    name_node = func_node.child_by_field_name("name")
    name = name_node.text.decode("utf-8", errors="replace")
    qname = _qualified_name(module_path, name)
    start_line = func_node.start_point[0] + 1
    end_line = func_node.end_point[0] + 1
    is_async = any(c.type == "async" for c in func_node.children)

    params_node = func_node.child_by_field_name("parameters")
    parameters = params_node.text.decode("utf-8", errors="replace") if params_node else None

    body_node = func_node.child_by_field_name("body")
    docstring = _extract_docstring(body_node, source)
    src = _capture_source(func_node, source, body_node)

    return Node(
        id=f"{file_path}:{name}:{NodeKind.FUNCTION}",
        name=name,
        kind=NodeKind.FUNCTION,
        file_path=file_path,
        start_line=start_line,
        end_line=end_line,
        docstring=docstring,
        qualified_name=qname,
        decorators=decorators if decorators else None,
        parameters=parameters,
        is_async=is_async,
        is_test=is_test,
        source=src,
        metadata=_function_facts(func_node),
    )


def _build_class_node(
    cls_node: Any,
    source: bytes,
    file_path: str,
    module_path: str,
    decorators: list[str],
    is_test: bool,
    class_prefix: str = "",
) -> tuple[Node, list[Node], list[Edge]]:
    """Build a Class node plus its Method nodes and nested class nodes."""
    name_node = cls_node.child_by_field_name("name")
    cls_name = name_node.text.decode("utf-8", errors="replace")
    full_cls_name = f"{class_prefix}{cls_name}"
    qname = _qualified_name(module_path, full_cls_name)
    start_line = cls_node.start_point[0] + 1
    end_line = cls_node.end_point[0] + 1

    body_node = cls_node.child_by_field_name("body")
    docstring = _extract_docstring(body_node, source)
    src = _capture_source(cls_node, source, body_node)

    # Extract base classes
    bases = _extract_base_classes(cls_node)

    # Build metadata (always includes base_classes, enriched for Pydantic/dataclass)
    metadata = _extract_class_metadata(cls_node, decorators, bases)
    attr_types, attr_names = class_attributes(cls_node, full_cls_name)  # declared receiver types for the call tracer
    if attr_types:
        metadata["attr_types"] = attr_types
    if attr_names:
        metadata["attr_names"] = attr_names

    cls_node_obj = Node(
        id=f"{file_path}:{full_cls_name}:{NodeKind.CLASS}",
        name=cls_name,
        kind=NodeKind.CLASS,
        file_path=file_path,
        start_line=start_line,
        end_line=end_line,
        docstring=docstring,
        qualified_name=qname,
        decorators=decorators if decorators else None,
        is_test=is_test,
        source=src,
        metadata=metadata if metadata else None,
    )

    # Extract methods and nested classes from body
    methods: list[Node] = []
    method_edges: list[Edge] = []

    if body_node:
        for child, _ in scope_statements(body_node):
            actual = child
            child_decorators: list[str] = []

            if child.type == "decorated_definition":
                child_decorators = _extract_decorators(child)
                actual_inner = child.child_by_field_name("definition")
                if actual_inner is None:
                    continue
                actual = actual_inner

            if actual.type == "function_definition":
                method = _build_method_node(actual, source, file_path, module_path, full_cls_name, child_decorators, is_test)
                owner = _add_method(cls_node_obj, method, child_decorators, methods, method_edges)
                _add_nested_symbols(actual, owner, source, file_path, module_path, is_test, methods, method_edges)

            elif actual.type == "class_definition":
                nested_cls, nested_methods, nested_edges = _build_class_node(
                    actual,
                    source,
                    file_path,
                    module_path,
                    child_decorators,
                    is_test,
                    class_prefix=f"{full_cls_name}.",
                )
                methods.append(nested_cls)
                method_edges.append(Edge(source_id=cls_node_obj.id, target_id=nested_cls.id, type=EdgeType.DEFINES))
                methods.extend(nested_methods)
                method_edges.extend(nested_edges)

    return cls_node_obj, methods, method_edges


def _add_method(cls_node: Node, method: Node, decorators: list[str], methods: list[Node], edges: list[Edge]) -> Node:
    """Add ``method`` to its class, and return the node its body's calls belong to.

    A property is one symbol, declared and typed by its getter: its ``@<name>.setter`` and ``@<name>.deleter``
    share the getter's id, so they add no node and their calls are the getter's node's (the property's)."""
    accessors = (f"@{method.name}.setter", f"@{method.name}.deleter")
    getter = next((m for m in methods if m.id == method.id), None) if any(d.strip() in accessors for d in decorators) else None
    if getter is not None:
        return getter
    methods.append(method)
    edges.append(Edge(source_id=cls_node.id, target_id=method.id, type=EdgeType.DEFINES))
    return method


def _build_method_node(
    func_node: Any,
    source: bytes,
    file_path: str,
    module_path: str,
    class_name: str,
    decorators: list[str],
    is_test: bool,
) -> Node:
    """Build a Method node from a tree-sitter function_definition inside a class."""
    name_node = func_node.child_by_field_name("name")
    method_name = name_node.text.decode("utf-8", errors="replace")
    qname = _qualified_name(module_path, class_name, method_name)
    start_line = func_node.start_point[0] + 1
    end_line = func_node.end_point[0] + 1
    is_async = any(c.type == "async" for c in func_node.children)

    params_node = func_node.child_by_field_name("parameters")
    parameters = params_node.text.decode("utf-8", errors="replace") if params_node else None

    body_node = func_node.child_by_field_name("body")
    docstring = _extract_docstring(body_node, source)
    src = _capture_source(func_node, source, body_node)

    return Node(
        id=f"{file_path}:{class_name}.{method_name}:{NodeKind.METHOD}",
        name=method_name,
        kind=NodeKind.METHOD,
        file_path=file_path,
        start_line=start_line,
        end_line=end_line,
        docstring=docstring,
        qualified_name=qname,
        decorators=decorators if decorators else None,
        parameters=parameters,
        is_async=is_async,
        is_test=is_test,
        source=src,
        metadata=_function_facts(func_node),
    )


def _marks(other_name: bool, imported: bool, capitals: bool) -> dict[str, Any]:
    """What a constant's metadata says of it: that it is another name for something (:func:`other_names`), that an import binds it, too.
    For one that is not a name in capitals of the module's own statements dead code has no verdict: a server may load ``application =
    app`` by its name, and nothing here says so."""
    said = {"other_name": other_name, "imported": imported}
    return {mark: True for mark, holds in said.items() if holds} | ({} if capitals else {"dead_code_roots": False})


def _constant(
    name: str, statement: Any, stored: Any, marks: dict[str, Any], source: bytes, file_path: str, module_path: str, is_test: bool
) -> Node:
    """A constant of a module (``MAX_RETRIES = 3``, ``API_URL: str = "..."``, ``Old = Order``), as the *statement* writes it. ``stored``:
    the part of it that sets this name."""
    type_node = stored.child_by_field_name("type") if stored.type == "assignment" else None
    written = {} if type_node is None else {"type_annotation": (type_node.text or b"").decode("utf-8", errors="replace")}
    return Node(
        id=f"{file_path}:{name}:{NodeKind.CONSTANT}",
        name=name,
        kind=NodeKind.CONSTANT,
        file_path=file_path,
        start_line=statement.start_point[0] + 1,
        end_line=statement.end_point[0] + 1,
        qualified_name=_qualified_name(module_path, name),
        is_test=is_test,
        source=source[statement.start_byte : statement.end_byte].decode("utf-8", errors="replace"),
        metadata=(written | marks) or None,
    )


def _extract_docstring(body_node: Any, source: bytes) -> str | None:
    """Extract docstring from function/class body block.

    Docstrings in tree-sitter-python are expression_statement > string nodes
    at the start of a body block.
    """
    if not body_node or not body_node.named_children:
        return None
    first = body_node.named_children[0]
    if first.type != "expression_statement":
        return None
    if not first.named_children:
        return None
    str_node = first.named_children[0]
    if str_node.type != "string":
        return None
    raw = source[str_node.start_byte : str_node.end_byte].decode("utf-8", errors="replace")
    for delim in ('"""', "'''", '"', "'"):
        if raw.startswith(delim) and raw.endswith(delim):
            return raw[len(delim) : -len(delim)].strip()
    return raw


def _capture_source(node: Any, source: bytes, body_node: Any) -> str:
    """Capture source for a symbol node per the 10-line rule.

    Symbols <= 10 lines get full source body.
    Symbols > 10 lines get signature + docstring only.
    """
    total_lines = node.end_point[0] - node.start_point[0] + 1
    full_source = source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")

    if total_lines <= _FULL_BODY_MAX_LINES:
        return full_source

    # Signature: everything up to the body block
    if body_node:
        sig = source[node.start_byte : body_node.start_byte].decode("utf-8", errors="replace").rstrip()
        docstring = _extract_docstring(body_node, source)
        if docstring:
            return f'{sig}\n    """{docstring}"""'
        return sig

    return full_source


def _extract_base_classes(cls_node: Any) -> list[str]:
    """Extract base class names from a class_definition node."""
    superclasses = cls_node.child_by_field_name("superclasses")
    if not superclasses:
        return []
    return [name_text(c) for c in superclasses.named_children]


def _extract_class_metadata(
    cls_node: Any,
    decorators: list[str],
    bases: list[str],
) -> dict[str, Any]:
    """Extract metadata for a class node.

    Always includes base_classes. Enriches Pydantic models and dataclasses
    with field information.
    """
    metadata: dict[str, Any] = {}

    if bases:
        metadata["base_classes"] = bases

    is_pydantic = any(b in ("BaseModel", "BaseSettings") for b in bases)
    is_dataclass = any(d.startswith("@dataclass") for d in decorators)

    if is_pydantic:
        metadata["is_pydantic"] = True
    if is_dataclass:
        metadata["is_dataclass"] = True

    if is_pydantic or is_dataclass:
        # Extract fields from body typed assignments
        body = cls_node.child_by_field_name("body")
        fields: dict[str, str] = {}
        if body:
            for stmt, _ in scope_statements(body):
                if stmt.type == "expression_statement" and stmt.named_children:
                    assignment = stmt.named_children[0]
                    if assignment.type == "assignment":
                        left = assignment.child_by_field_name("left")
                        type_ann = assignment.child_by_field_name("type")
                        if left and type_ann and left.type == "identifier":
                            fields[left.text.decode("utf-8", errors="replace")] = type_ann.text.decode("utf-8", errors="replace")
        if fields:
            metadata["fields"] = fields

    return metadata


# ---------------------------------------------------------------------------
# Import metadata extraction (captured at parse time for import_resolver)
# ---------------------------------------------------------------------------


def _extract_import_metadata(tree: Tree, places: Places) -> list[dict[str, Any]]:
    """Extract import statements from a parsed tree as serializable dicts.

    Called during parse_repo() to store import data on File node metadata,
    so import_resolver can consume it without re-reading files from disk.

    Returns a list of import records matching the shape expected by
    import_resolver._build_raw_imports_from_metadata().

    Imports are collected in source order from module scope, including conditional
    blocks (``if``/``try``/``except``/``with``), and from function and class bodies;
    the latter are marked ``"deferred": True`` (bound only when the body runs).
    """
    imports: list[dict[str, Any]] = []
    _collect_import_metadata(tree.root_node, places, imports, deferred=False)
    return imports


# Statement containers that can hold an import statement (expressions never can).
_IMPORT_CONTAINERS = frozenset({
    "block", "if_statement", "elif_clause", "else_clause", "try_statement", "except_clause",
    "except_group_clause", "finally_clause", "with_statement", "for_statement", "while_statement",
    "match_statement", "case_clause", "decorated_definition",
})


def _collect_import_metadata(node: Any, places: Places, out: list[dict[str, Any]], deferred: bool, branch: bool = False) -> None:
    for child in node.children:
        if child.type == "import_statement":
            recs = _parse_import_stmt_meta(child, places)
        elif child.type == "import_from_statement":
            rec = _parse_from_import_stmt_meta(child, places)
            recs = [rec] if rec is not None else []
        elif child.type in ("function_definition", "class_definition"):
            body = child.child_by_field_name("body")
            if body is not None:
                own: list[dict[str, Any]] = []
                _collect_import_metadata(body, places, own, deferred=True)
                shared = _declared_global(body) if own else frozenset()
                for rec in own:
                    if not shared.isdisjoint(bound_by_record(rec)):  # it binds the name for the whole file, once it runs
                        del rec["deferred"]
                        rec["branch"] = True
                out += own
            continue
        elif child.type in _IMPORT_CONTAINERS:
            _collect_import_metadata(child, places, out, deferred, branch=True)
            continue
        else:
            continue
        for rec in recs:
            if deferred:
                rec["deferred"] = True
            elif branch:
                rec["branch"] = True
            out.append(rec)


def _declared_global(block: Any) -> frozenset[str]:
    """The names that a function body declares ``global``, not those of a function inside."""
    found: set[str] = set()
    for child in block.children:
        if child.type == "global_statement":
            found.update(name_text(name) for name in child.named_children)
        elif child.type in _IMPORT_CONTAINERS and child.type != "decorated_definition":
            found |= _declared_global(child)
    return frozenset(found)


def _parse_import_stmt_meta(node: Any, places: Places) -> list[dict[str, Any]]:
    """Parse ``import X``, ``import X.Y.Z``, ``import X as Y`` into metadata dicts."""
    results: list[dict[str, Any]] = []
    line = node.start_point[0] + 1
    for child in node.named_children:
        if child.type == "dotted_name":
            module_path = child.text.decode("utf-8", errors="replace")
            results.append({
                "module_path": module_path,
                "names": [],
                "style": "import",
                "is_relative": False,
                "dot_count": 0,
                "is_star": False,
                "line": line,
                "at": [places.of(child)],
            })
        elif child.type == "aliased_import":
            dotted = None
            alias = None
            for sub in child.named_children:
                if sub.type == "dotted_name":
                    dotted = sub.text.decode("utf-8", errors="replace")
                elif sub.type == "identifier" and dotted is not None:
                    alias = sub.text.decode("utf-8", errors="replace")
            if dotted:
                results.append({
                    "module_path": dotted,
                    "names": [[dotted.rsplit(".", 1)[-1], alias]],
                    "style": "import",
                    "is_relative": False,
                    "dot_count": 0,
                    "is_star": False,
                    "line": line,
                    "at": [places.of(child)] * 2,
                })
    return results


def _parse_from_import_stmt_meta(node: Any, places: Places) -> dict[str, Any] | None:
    """Parse ``from X import Y, Z`` into a metadata dict."""
    line = node.start_point[0] + 1
    module_path = ""
    is_relative = False
    dot_count = 0
    names: list[list[str | None]] = []
    at: list[list[int]] = []  # the module, then the names
    module_found = False

    for child in node.named_children:
        if child.type == "relative_import":
            at.append(places.of(child))
            is_relative = True
            for sub in child.children:
                if sub.type == "import_prefix":
                    dot_count = len(sub.text.decode("utf-8", errors="replace"))
                elif sub.type == "dotted_name":
                    module_path = sub.text.decode("utf-8", errors="replace")
            module_found = True
        elif child.type == "dotted_name" and not module_found:
            at.append(places.of(child))
            module_path = child.text.decode("utf-8", errors="replace")
            module_found = True
        elif child.type == "dotted_name" and module_found:
            name = child.text.decode("utf-8", errors="replace")
            names.append([name, None])
            at.append(places.of(child))
        elif child.type == "aliased_import":
            original = None
            alias = None
            for sub in child.named_children:
                if sub.type in ("dotted_name", "identifier") and original is None:
                    original = sub.text.decode("utf-8", errors="replace")
                elif sub.type == "identifier" and original is not None:
                    alias = sub.text.decode("utf-8", errors="replace")
            if original:
                names.append([original, alias])
                at.append(places.of(child))
        elif child.type == "wildcard_import":
            return {
                "module_path": module_path,
                "names": [],
                "style": "from_import",
                "is_relative": is_relative,
                "dot_count": dot_count,
                "is_star": True,
                "line": line,
                "at": at,
            }

    if not module_found and not is_relative:
        return None

    return {
        "module_path": module_path,
        "names": names,
        "style": "from_import",
        "is_relative": is_relative,
        "dot_count": dot_count,
        "is_star": False,
        "line": line,
        "at": at,
    }
