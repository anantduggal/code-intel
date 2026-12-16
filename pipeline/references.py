"""Pipeline stage: record where each name is *read* in every Python file.

A read is any load of a bare name or an attribute name (``foo``, ``x.foo``), including
inside f-string interpolations (``f"{foo}"``), a string literal passed to ``getattr``/``hasattr``/``setattr``/``delattr``, an
``__all__`` entry, or the original name in ``from m import foo as bar``. A computed
getattr/hasattr name with a literal start is stored as a read of ``do_*`` (any object:
every name with that prefix may be reached) or ``self.do_*`` (``getattr(self, "do_" + cmd)``:
only the reader's class, its bases and its subclasses).
Definitions, assignment targets, parameters, keyword-argument names and plain
imports are not reads.

Dead-code detection uses this as a coarse, unresolved liveness signal (the rule
vulture applies): a symbol with no callers whose bare name is read outside its own
definition is only *possibly* dead. Reads are stored per file on the File node
(``metadata["name_reads"] = {name: [line, ...]}``) so incremental builds keep them.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import tree_sitter_python
from tree_sitter import Language, Parser

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph

logger = logging.getLogger(__name__)

PY_LANGUAGE = Language(tree_sitter_python.language())

#: Lines kept per (file, name): enough to find one read outside the symbol's own span.
MAX_LINES_PER_NAME = 8

_ATTR_STRING_FUNCS = frozenset({"getattr", "hasattr", "setattr", "delattr"})
_TARGET_GROUPS = frozenset({
    "pattern_list", "tuple_pattern", "list_pattern", "list_splat_pattern",
    "parenthesized_expression", "as_pattern_target", "expression_list",
})


def collect_name_reads(
    graph: KnowledgeGraph,
    repo_path: Path,
    changed_files: set[str] | None = None,
) -> KnowledgeGraph:
    """Store each Python File node's name reads in its metadata (``name_reads``)."""
    parser = Parser(PY_LANGUAGE)
    files = 0
    for node in graph.iter_nodes():
        if node.kind != NodeKind.FILE or not node.file_path.endswith(".py"):
            continue
        if changed_files is not None and node.file_path not in changed_files:
            continue
        try:
            source = (repo_path / node.file_path).read_bytes()
        except OSError:
            continue
        tree = parser.parse(source)
        reads: dict[str, list[int]] = {}
        for name, line in _reads(tree.root_node, store=False):
            lines = reads.setdefault(name, [])
            if len(lines) < MAX_LINES_PER_NAME and (not lines or lines[-1] != line):
                lines.append(line)
        if node.metadata is None:
            node.metadata = {}
        node.metadata["name_reads"] = reads
        exported = module_dunder_all(tree.root_node)
        if exported:
            node.metadata["dunder_all"] = exported
        else:
            node.metadata.pop("dunder_all", None)
        files += 1
    logger.info("Name reads collected for %d files", files)
    return graph


def read_names_in_source(source: bytes, parser: Parser | None = None) -> Iterator[tuple[str, int]]:
    """Yield ``(name, line)`` for every name read in a Python source file (see module docstring)."""
    tree = (parser or Parser(PY_LANGUAGE)).parse(source)
    yield from _reads(tree.root_node, store=False)


def module_dunder_all(root: Any) -> list[str]:
    """String entries of module-level ``__all__ = [...]`` / ``__all__ += [...]`` assignments."""
    out: list[str] = []
    for stmt in root.named_children:
        expr = stmt.named_children[0] if stmt.type == "expression_statement" and stmt.named_children else None
        if expr is None or expr.type not in ("assignment", "augmented_assignment"):
            continue
        left, right = expr.child_by_field_name("left"), expr.child_by_field_name("right")
        if left is None or right is None or left.type != "identifier" or _text(left) != "__all__":
            continue
        for item in right.named_children:
            value = _string_value(item)
            if value and value not in out:
                out.append(value)
    return out


def _text(node: Any) -> str:
    return node.text.decode("utf-8", errors="replace")


def _line(node: Any) -> int:
    return node.start_point[0] + 1


def _string_value(node: Any) -> str | None:
    if node.type != "string":
        return None
    parts = [c for c in node.named_children if c.type == "string_content"]
    if len(parts) != 1 or any(c.type == "interpolation" for c in node.named_children):
        return None
    return _text(parts[0])


_IDENT_PREFIX = re.compile(r"[A-Za-z_][A-Za-z0-9_]+")


def _string_prefix(node: Any) -> str | None:
    """The literal start of a computed attribute name: ``"_handle_" + kind``, ``f"_handle_{kind}"`` or
    ``"_handle_%s" % kind`` -> ``_handle_``. getattr dispatch by prefix (cmd.Cmd's ``do_``, visitor ``visit_``)
    reaches every method with that prefix, so the prefix is stored as a read of ``prefix*``."""
    head = None
    if node.type == "binary_operator" and node.child_by_field_name("operator") is not None:
        op = _text(node.child_by_field_name("operator"))
        left = node.child_by_field_name("left")
        value = _string_value(left) if left is not None else None
        if op == "+" and value:
            head = value
        elif op == "%" and value and "%" in value:
            head = value.split("%", 1)[0]
    elif node.type == "string":
        parts = node.named_children
        content = [c for c in parts if c.type in ("string_content", "interpolation")]
        if len(content) >= 2 and content[0].type == "string_content" and content[1].type == "interpolation":
            head = _text(content[0])
    if head and _IDENT_PREFIX.fullmatch(head):
        return head
    return None


def _is_self(node: Any) -> bool:
    """``self`` / ``cls`` / ``self.__class__`` / ``type(self)``: getattr on these reaches the reader's own class."""
    if node.type == "identifier":
        return _text(node) in ("self", "cls")
    if node.type == "attribute":
        obj, attr = node.child_by_field_name("object"), node.child_by_field_name("attribute")
        return obj is not None and attr is not None and _text(attr) == "__class__" and _is_self(obj)
    if node.type == "call":
        fn, args = node.child_by_field_name("function"), node.child_by_field_name("arguments")
        inner = list(args.named_children) if args is not None else []
        return fn is not None and _text(fn) == "type" and len(inner) == 1 and _is_self(inner[0])
    return False


def _reads(node: Any, store: bool) -> Iterator[tuple[str, int]]:  # noqa: C901 - one dispatch over node types
    t = node.type
    if t == "identifier":
        if not store:
            yield _text(node), _line(node)
        return
    if t == "attribute":
        obj = node.child_by_field_name("object")
        attr = node.child_by_field_name("attribute")
        if obj is not None:
            yield from _reads(obj, store=False)
        if attr is not None and not store:
            yield _text(attr), _line(attr)
        return
    if t in ("import_statement", "future_import_statement"):
        for alias in (c for c in node.named_children if c.type == "aliased_import"):
            name = alias.child_by_field_name("name")
            if name is not None:
                yield _text(name).rsplit(".", 1)[-1], _line(name)
        return
    if t == "import_from_statement":
        for alias in node.children_by_field_name("name"):
            if alias.type == "aliased_import":
                name = alias.child_by_field_name("name")
                if name is not None:
                    yield _text(name), _line(name)
        return
    if t in ("global_statement", "nonlocal_statement"):
        return
    if t in ("function_definition", "class_definition"):
        for child in node.children:
            if child == node.child_by_field_name("name"):
                continue
            if child.type == "parameters":
                yield from _param_reads(child)
            elif child.type == "argument_list":  # class bases / keywords
                yield from _call_args(child)
            else:
                yield from _reads(child, store=False)
        return
    if t == "lambda":
        params = node.child_by_field_name("parameters")
        if params is not None:
            yield from _param_reads(params)
        body = node.child_by_field_name("body")
        if body is not None:
            yield from _reads(body, store=False)
        return
    if t in ("assignment", "augmented_assignment"):
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        ann = node.child_by_field_name("type")
        if left is not None:
            # ``x += 1`` reads x; ``x = 1`` does not (but ``a.b = 1`` reads a)
            yield from _reads(left, store=(t == "assignment"))
            if left.type == "identifier" and _text(left) == "__all__" and right is not None:
                for item in right.named_children:
                    value = _string_value(item)
                    if value:
                        yield value, _line(item)
        if ann is not None:
            yield from _reads(ann, store=False)
        if right is not None:
            yield from _reads(right, store=False)
        return
    if t in ("for_statement", "for_in_clause"):
        left = node.child_by_field_name("left")
        for child in node.children:
            yield from _reads(child, store=(child == left))
        return
    if t == "as_pattern":
        alias = node.child_by_field_name("alias")
        for child in node.children:
            yield from _reads(child, store=(child == alias))
        return
    if t == "named_expression":
        value = node.child_by_field_name("value")
        if value is not None:
            yield from _reads(value, store=False)
        return
    if t == "keyword_argument":
        value = node.child_by_field_name("value")
        if value is not None:
            yield from _reads(value, store=False)
        return
    if t == "call":
        fn = node.child_by_field_name("function")
        args = node.child_by_field_name("arguments")
        if fn is not None:
            yield from _reads(fn, store=False)
            if fn.type == "identifier" and _text(fn) in _ATTR_STRING_FUNCS and args is not None:
                positional = [a for a in args.named_children if a.type not in ("keyword_argument", "comment")]
                if len(positional) >= 2:
                    value = _string_value(positional[1])
                    if value:
                        yield value, _line(positional[1])
                    elif _text(fn) in ("getattr", "hasattr"):  # setattr with a prefix creates names, reads none
                        prefix = _string_prefix(positional[1])
                        if prefix:
                            scope = "self." if _is_self(positional[0]) else ""
                            yield f"{scope}{prefix}*", _line(positional[1])
        if args is not None:
            yield from _call_args(args) if args.type == "argument_list" else _reads(args, store=False)
        return
    if t in _TARGET_GROUPS and store:
        for child in node.named_children:
            yield from _reads(child, store=True)
        return
    if t == "string":
        # an f-string reads the names in its {interpolations}: `TAG = f"{PREFIX}-tag"` reads PREFIX (a module-level
        # constant read only this way was reported dead at main 81a8c9a); the literal text is not a read
        for child in node.named_children:
            if child.type == "interpolation":
                yield from _reads(child, store=False)
        return
    if t in ("comment", "keyword_identifier"):
        return
    for child in node.children:
        yield from _reads(child, store=False)


def _call_args(args: Any) -> Iterator[tuple[str, int]]:
    for child in args.named_children:
        yield from _reads(child, store=False)


def _param_reads(params: Any) -> Iterator[tuple[str, int]]:
    """Parameter defaults and annotations are reads; parameter names are not."""
    for p in params.named_children:
        if p.type == "identifier":
            continue
        for field in ("value", "type"):
            sub = p.child_by_field_name(field)
            if sub is not None:
                yield from _reads(sub, store=False)
