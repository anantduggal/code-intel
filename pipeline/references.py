"""Pipeline stage: record where each name is *read* in every Python file, and (:func:`names_read`, at its end) in every TypeScript and
JavaScript file.

A read is any load of a bare name or an attribute name (``foo``, ``x.foo``), including
inside f-string interpolations (``f"{foo}"``), a string literal passed to ``getattr``/``hasattr``/``setattr``/``delattr``, an
``__all__`` entry, or the original name in ``from m import foo as bar``. A computed
getattr/hasattr name with a literal start is stored as a read of ``do_*`` (any object:
every name with that prefix may be reached) or ``self.do_*`` (``getattr(self, "do_" + cmd)``:
only the reader's class, its bases and its subclasses).
Definitions, assignment targets, parameters, keyword-argument names and plain
imports are not reads. Nor is an attribute read through a name that stands only for a
module outside the repository (``os.path.join``, ``whisper.tokenizer.get_tokenizer``):
it cannot reach a repository symbol (pipeline/module_roots.py).

Dead-code detection uses this as a coarse, unresolved liveness signal (the rule
vulture applies): a symbol with no callers whose bare name is read outside its own
definition is only *possibly* dead. Reads are stored per file on the File node
(``metadata["name_reads"] = {name: [line, ...]}``) so incremental builds keep them.
"""

from __future__ import annotations

import functools
import logging
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping
from itertools import chain, pairwise
from pathlib import Path
from types import MappingProxyType
from typing import Any, NamedTuple

import tree_sitter_python
from tree_sitter import Language, Parser, Query, QueryCursor, Tree

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.frameworks import tsast
from pipeline.languages.of_file import is_python
from pipeline.module_roots import foreign_roots, repo_tops
from pipeline.parse_cache import cached_parse
from pipeline.source import read_source
from pipeline.ts_scopes import names_bound_by
from pipeline.unused_imports import unread_imports
from pipeline.unused_nested import unread_nested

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
    """Store in each Python File node's metadata its name reads (``name_reads``), its unread imports
    (``unread_imports``, see pipeline/unused_imports.py), the lines of the nested functions their owner never reads
    (``unread_nested``, see pipeline/unused_nested.py) and its ``__all__`` entries (``dunder_all``)."""
    parser = Parser(PY_LANGUAGE)
    files = 0
    tops = repo_tops((n.file_path for n in graph.iter_nodes() if n.kind == NodeKind.FILE), repo_path)
    registered = _registered_names(graph)
    too_deep = 0
    for node, source in _python_sources(graph, repo_path, changed_files):
        tree = cached_parse(parser, source)
        if node.metadata is None:
            node.metadata = {}
        try:
            reads, import_uses = _file_reads(tree, tops, registered)
        except RecursionError:
            # One expression nested too deep to walk (a generated table, a sum of thousands of terms). Read the file
            # conservatively instead: a superset of its reads (_every_identifier) and nothing claimed unread, so no
            # reader of these facts can call a symbol or an import unused because of this file. The build goes on.
            too_deep += 1
            node.metadata.pop("name_reads", None)
            node.metadata["name_reads"] = _every_identifier(tree.root_node)
            for key in ("unread_imports", "unread_nested"):
                node.metadata.pop(key, None)
            try:
                _set_or_drop(node.metadata, "dunder_all", module_dunder_all(tree.root_node))
            except RecursionError:
                node.metadata.pop("dunder_all", None)
            files += 1
            continue
        # A reused File can acquire unbound_imports during resolution. Reinsert
        # read facts after it, as in a clean build. The database stores JSON text,
        # so replacing existing dict values in place changes three rows on a rename.
        node.metadata.pop("name_reads", None)
        node.metadata["name_reads"] = reads
        _set_or_drop(node.metadata, "unread_imports", [u.row() for u in unread_imports(tree, import_uses, source)])
        _set_or_drop(node.metadata, "unread_nested", unread_nested(tree.root_node, import_uses))
        _set_or_drop(node.metadata, "dunder_all", module_dunder_all(tree.root_node))
        files += 1
    logger.info("Name reads collected for %d files", files)
    if too_deep:
        logger.warning(
            "Name reads: %d file(s) nested too deeply to walk were read conservatively (a superset of their reads)", too_deep
        )
    return graph


def _python_sources(
    graph: KnowledgeGraph, repo_path: Path, changed_files: set[str] | None
) -> Iterator[tuple[Node, bytes]]:
    for node in graph.iter_nodes():
        if node.kind != NodeKind.FILE or not is_python(node):
            continue
        if changed_files is not None and node.file_path not in changed_files:
            continue
        try:
            yield node, read_source(repo_path / node.file_path)
        except OSError:
            continue


_PLAIN_DECORATORS = frozenset({
    "property", "staticmethod", "classmethod", "abstractmethod", "abc.abstractmethod", "cached_property",
    "functools.cached_property", "overload", "typing.overload", "override", "typing.override", "typing_extensions.override",
    "cache", "functools.cache", "lru_cache", "functools.lru_cache", "wraps", "functools.wraps", "dataclass",
    "dataclasses.dataclass", "final", "typing.final", "contextmanager", "contextlib.contextmanager",
})


def _registered_names(graph: KnowledgeGraph) -> frozenset[str]:
    """Names of repository functions, methods and classes with a decorator that may register them somewhere (any but
    the plain wrappers above): ``@torch.library.custom_op("ns::gelu")`` makes ``gelu`` callable as
    ``torch.ops.ns.gelu``, through an outside module, so a read of that shape keeps its name."""
    kinds = (NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS)
    return frozenset(
        n.name for n in graph.iter_nodes()
        if n.kind in kinds and any(_registering(d) for d in n.decorators or ())
    )


def _registering(decorator: str) -> bool:
    name = decorator.lstrip("@").split("(", 1)[0].strip()
    return name not in _PLAIN_DECORATORS and not name.endswith((".setter", ".getter", ".deleter"))


def _every_identifier(root: Any) -> dict[str, list[int]]:
    """A superset of a file's name reads, found by one tree-sitter query (no Python recursion, however deep the tree),
    MAX_LINES_PER_NAME distinct lines per name: every identifier; every string that reads as a name (a getattr / hasattr
    / setattr / delattr name, an ``__all__`` entry), and its leading name run as a getattr prefix ``run*`` (over-broad
    on purpose: it may keep more alive, never less); ``self.*`` at every ``getattr`` / ``hasattr`` on ``self`` (a method
    dispatch by computed name may reach any method of the reader's class family)."""
    from tree_sitter import QueryCursor

    captures = QueryCursor(_identifier_query()).captures(root)
    found = [(node, key) for key in ("id", "s", "call") for node in captures.get(key, [])]
    reads: dict[str, list[int]] = {}

    def add(name: str, line: int) -> None:
        lines = reads.setdefault(name, [])
        if not lines or lines[-1] != line:
            lines.append(line)

    for node, key in sorted(found, key=lambda pair: (pair[0].start_byte, pair[1])):
        line = node.start_point[0] + 1
        if key == "id":
            add(_text(node), line)
        elif key == "s":
            text = _text(node)
            if _IDENT.fullmatch(text):
                add(text, line)
            if run := _IDENT.match(text):
                add(run.group(0) + "*", line)
        elif _getattr_on_self(node):
            add("self.*", line)
    return {name: _kept(lines) for name, lines in reads.items()}


def _getattr_on_self(call: Any) -> bool:
    fn, args = call.child_by_field_name("function"), call.child_by_field_name("arguments")
    if fn is None or args is None or _text(fn) not in ("getattr", "hasattr"):
        return False
    first = next((a for a in args.named_children if a.type not in ("keyword_argument", "comment")), None)
    return first is not None and _text(first) == "self"


@functools.cache
def _identifier_query() -> Any:
    from tree_sitter import Query

    return Query(PY_LANGUAGE, "(identifier) @id (string_content) @s (call function: (identifier)) @call")


def _file_reads(
    tree: Any, tops: frozenset[str], registered: frozenset[str] = frozenset()
) -> tuple[dict[str, list[int]], dict[str, list[int]]]:
    """(name reads, kept to MAX_LINES_PER_NAME distinct lines per name; every line of each import use). *tops*: the
    repository's top-level module names (pipeline/module_roots.py). A read through an outside module is dropped
    unless its name is in *registered* (see ``_registered_names``)."""
    every = list(_reads(tree.root_node, store=False))
    foreign = {key for key in _foreign_lines(tree, every, tops) if key[0] not in registered}
    reads: dict[str, list[int]] = {}
    import_uses: dict[str, list[int]] = {}
    for name, line, kind in every:
        if kind in IMPORT_USES:
            import_uses.setdefault(name, []).append(line)
        if kind in _NOT_NAME_READS or (name, line) in foreign:
            continue
        lines = reads.setdefault(name, [])
        if not lines or lines[-1] != line:
            lines.append(line)
    return {name: _kept(sorted(set(lines))) for name, lines in reads.items()}, import_uses


def _foreign_lines(tree: Any, reads: list[Read], tops: frozenset[str]) -> set[tuple[str, int]]:
    """(name, line) pairs where every read of the name goes through a name that stands only for an outside module."""
    roots = foreign_roots(tree, tops, Counter(r.name for r in reads if r.kind in (NAME, OBJ)))
    if not roots:
        return set()
    through = _reads_through(reads, roots)
    names = Counter((r.name, r.line) for r in reads if r.kind not in _NOT_NAME_READS)
    return {key for key, n in through.items() if n == names[key]}


def _reads_through(reads: list[Read], roots: frozenset[str]) -> Counter[tuple[str, int]]:
    """How many attribute reads of each (name, line) go through one of *roots*."""
    through: Counter[tuple[str, int]] = Counter()
    for r in reads:
        root, _, attr = r.name.partition(" ")
        if r.kind == ROOTED and root in roots:
            through[(attr, r.line)] += 1
    return through


def _set_or_drop(meta: dict[str, Any], key: str, value: list[Any]) -> None:
    meta.pop(key, None)
    if value:
        meta[key] = value


def read_names_in_source(source: bytes, parser: Parser | None = None) -> Iterator[tuple[str, int]]:
    """Yield ``(name, line)`` for every name read in a Python source file (see module docstring)."""
    tree = cached_parse(parser or Parser(PY_LANGUAGE), source)
    for name, line, kind in _reads(tree.root_node, store=False):
        if kind not in _NOT_NAME_READS:
            yield name, line


def module_dunder_all(root: Any) -> list[str]:
    """String entries of module-level ``__all__``: ``= [...]``, ``+= [...]``, ``= [...] + [...]``,
    ``.extend([...])`` and ``.append("x")``."""
    out: list[str] = []
    for stmt in root.named_children:
        expr = stmt.named_children[0] if stmt.type == "expression_statement" and stmt.named_children else None
        for item in _dunder_all_items(expr) if expr is not None else ():
            entry = _string_value(item)
            if entry and entry not in out:
                out.append(entry)
    return out


def _dunder_all_items(expr: Any) -> list[Any]:
    """The string nodes *expr* adds to ``__all__``, when it is an assignment to it or an extend / append call."""
    if expr.type in ("assignment", "augmented_assignment"):
        left, right = expr.child_by_field_name("left"), expr.child_by_field_name("right")
        is_all = left is not None and left.type == "identifier" and _text(left) == "__all__"
        return list(_all_items(right)) if is_all and right is not None else []
    return _dunder_all_grown(expr) if expr.type == "call" else []


def _dunder_all_grown(call: Any) -> list[Any]:
    """``__all__.extend([...])`` -> its strings; ``__all__.append("x")`` -> that string."""
    fn, args = call.child_by_field_name("function"), call.child_by_field_name("arguments")
    if fn is None or args is None or args.type != "argument_list" or _text(fn) not in _ALL_GROWERS:
        return []
    positional = _positional(args)
    if not positional:
        return []
    return [positional[0]] if _text(fn) == "__all__.append" else list(_all_items(positional[0]))


#: Calls that add to ``__all__``
_ALL_GROWERS = frozenset({"__all__.extend", "__all__.append"})


def _all_items(value: Any) -> Iterator[Any]:
    """The string items of an ``__all__`` value: a list or tuple of strings, or a ``+`` of them."""
    if value.type == "binary_operator":
        for side in (value.child_by_field_name("left"), value.child_by_field_name("right")):
            if side is not None:
                yield from _all_items(side)
        return
    yield from (item for item in value.named_children if _string_value(item))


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


def _strings_in(node: Any) -> Iterator[Any]:
    """The plain text parts of every string literal under *node*."""
    stack = [node]
    while stack:
        cur = stack.pop()
        if cur.type == "string_content":
            yield cur
        else:
            stack.extend(cur.named_children)


_IDENT_PREFIX = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _string_prefix(node: Any) -> str | None:
    """The literal start of a computed attribute name: ``"_handle_" + kind``, ``f"_handle_{kind}"`` or
    ``"_handle_%s" % kind`` -> ``_handle_``. getattr dispatch by prefix (cmd.Cmd's ``do_``, visitor ``visit_``)
    reaches every method with that prefix, so the prefix is stored as a read of ``prefix*``."""
    head = _operator_head(node) if node.type == "binary_operator" else _fstring_head(node) if node.type == "string" else None
    return head if head and _IDENT_PREFIX.fullmatch(head) else None


def _operator_head(node: Any) -> str | None:
    """``"_handle_" + kind`` -> ``_handle_``; ``"_handle_%s" % kind`` -> ``_handle_``."""
    op, left = node.child_by_field_name("operator"), node.child_by_field_name("left")
    value = _string_value(left) if op is not None and left is not None else None
    if not value:
        return None
    if _text(op) == "+":
        return value
    return value.split("%", 1)[0] if _text(op) == "%" and "%" in value else None


def _fstring_head(node: Any) -> str | None:
    """``f"_handle_{kind}"`` -> ``_handle_``: the literal text before the first interpolation."""
    content = [c for c in node.named_children if c.type in ("string_content", "interpolation")]
    if len(content) >= 2 and content[0].type == "string_content" and content[1].type == "interpolation":
        return _text(content[0])
    return None


def _is_self(node: Any) -> bool:
    """``self`` / ``cls`` / ``self.__class__`` / ``type(self)``: getattr on these reaches the reader's own class."""
    if node.type == "identifier":
        return _text(node) in ("self", "cls")
    if node.type == "attribute":
        obj, attr = node.child_by_field_name("object"), node.child_by_field_name("attribute")
        return obj is not None and attr is not None and _text(attr) == "__class__" and _is_self(obj)
    return node.type == "call" and _is_type_of_self(node)


def _is_type_of_self(call: Any) -> bool:
    fn, args = call.child_by_field_name("function"), call.child_by_field_name("arguments")
    inner = list(args.named_children) if args is not None else []
    return fn is not None and _text(fn) == "type" and len(inner) == 1 and _is_self(inner[0])


class Read(NamedTuple):
    """One read: the name (or ``obj.attr`` chain, or ``prefix*``), its line, and its kind (NAME ... ANNOT)."""

    name: str
    line: int
    kind: str


#: Read kinds.
NAME = "name"  # a bare load: ``foo``, ``foo()``
OBJ = "obj"  # a bare name that is the object of an attribute: the ``foo`` of ``foo.bar``
ATTR = "attr"  # an attribute name: the ``bar`` of ``foo.bar``
CHAIN = "chain"  # ``foo.bar`` itself, for an identifier ``foo``: tells ``import a.b`` from ``import a.c``
ALIAS = "alias"  # the original name in ``from m import foo as bar``: a read of ``m.foo``, not of a local ``foo``
STRING = "string"  # a name passed as a string to getattr / hasattr / setattr / delattr, or a getattr prefix
ALL = "all"  # an ``__all__`` entry
ANNOT = "annot"  # an identifier inside a string annotation: ``def f(x: "Order")``
ROOTED = "rooted"  # "root attr" for a module member read through a name: ``os.path.join`` gives "os path", "os join"
#: ``name_reads`` keeps every kind but these, so its content is what it was before they existed.
_NOT_NAME_READS = frozenset({CHAIN, ANNOT, ROOTED})
#: An import is used by a read of its bound name of one of these kinds, or by a chain through it.
IMPORT_USES = frozenset({NAME, OBJ, ALL, ANNOT, CHAIN})

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

Reader = Callable[[Any, bool], Iterator[Read]]


def _reads(node: Any, store: bool) -> Iterator[Read]:
    """Every read under *node*, in source order. *store*: the node is an assignment target, where a bare name is
    bound, not read. Returns the node type's reader (``_READERS``) without wrapping it, so a deep tree costs one
    frame per level."""
    return _READERS.get(node.type, _read_children)(node, store)


def _read_children(node: Any, _store: bool) -> Iterator[Read]:
    for child in node.children:
        yield from _reads(child, store=False)


def _read_nothing(_node: Any, _store: bool) -> Iterator[Read]:
    return iter(())


def _read_identifier(node: Any, store: bool) -> Iterator[Read]:
    if not store:
        yield Read(_text(node), _line(node), NAME)


def _read_attribute(node: Any, store: bool) -> Iterator[Read]:
    obj, attr = node.child_by_field_name("object"), node.child_by_field_name("attribute")
    if obj is not None and obj.type == "identifier":
        yield Read(_text(obj), _line(obj), OBJ)
        if attr is not None:
            yield Read(f"{_text(obj)}.{_text(attr)}", _line(obj), CHAIN)
    elif obj is not None:
        yield from _reads(obj, store=False)
    if attr is not None and not store:
        yield Read(_text(attr), _line(attr), ATTR)
        if (root := _module_member_root(obj)) is not None:
            yield Read(f"{root} {_text(attr)}", _line(attr), ROOTED)


def _module_member_root(obj: Any) -> str | None:
    """``a`` for an attribute's object ``a`` or ``a.b``: the attribute is then at most a module's member
    (``os.path.join``, ``whisper.tokenizer.get_tokenizer``). Deeper (``flask.g.store.load``), it is an attribute of
    an object, which may be the repository's; None then, and for any object that is not a dotted name."""
    if obj is not None and obj.type == "attribute":
        obj = obj.child_by_field_name("object")
    return _text(obj) if obj is not None and obj.type == "identifier" else None


def _read_import(node: Any, _store: bool) -> Iterator[Read]:
    for alias in (c for c in node.named_children if c.type == "aliased_import"):
        name = alias.child_by_field_name("name")
        if name is not None:
            yield Read(_text(name).rsplit(".", 1)[-1], _line(name), ALIAS)


def _read_import_from(node: Any, _store: bool) -> Iterator[Read]:
    for alias in node.children_by_field_name("name"):
        name = alias.child_by_field_name("name") if alias.type == "aliased_import" else None
        if name is not None:
            yield Read(_text(name), _line(name), ALIAS)


def _read_annotation(node: Any, _store: bool) -> Iterator[Read]:
    # names in an annotation's strings are the forward references a TYPE_CHECKING import exists for
    yield from _type_strings(node)
    yield from _read_children(node, False)


def _type_strings(node: Any) -> Iterator[Read]:
    for sub in _strings_in(node):
        for m in _IDENT.finditer(_text(sub)):
            yield Read(m.group(), _line(sub), ANNOT)


def _read_subscript(node: Any, store: bool) -> Iterator[Read]:
    # `MaybeOrder = Optional['Order']` outside an annotation: a string argument of a typing generic is a forward
    # reference too. Only of one: `Settings['json']` and `Literal['json']` read no name, and of `Annotated` only the
    # type is one.
    generic = _generic_name(node.child_by_field_name("value"))
    if generic is not None:
        args = node.children_by_field_name("subscript")
        for sub in args[:1] if generic == "Annotated" else args:
            for part in sub.named_children if sub.type == "list" else (sub,):
                if part.type == "string":
                    yield from _type_strings(part)
    yield from _read_children(node, store)


#: Generics of the builtins, typing and collections.abc whose arguments are types (``Literal``'s are values)
_TYPE_GENERICS = frozenset(
    {
        *("list", "dict", "set", "frozenset", "tuple", "type"),
        *("List", "Dict", "Set", "FrozenSet", "Tuple", "Type", "DefaultDict", "OrderedDict", "Counter", "Deque"),
        *("ChainMap", "Optional", "Union", "ClassVar", "Final", "Callable", "Annotated", "TypeGuard", "TypeIs"),
        *("Required", "NotRequired", "ReadOnly", "Unpack", "Concatenate", "Iterable", "Iterator", "Generator"),
        *("Sequence", "MutableSequence", "Mapping", "MutableMapping", "AbstractSet", "MutableSet", "Collection"),
        *("Container", "Reversible", "Awaitable", "Coroutine", "AsyncIterable", "AsyncIterator", "AsyncGenerator"),
        *("ContextManager", "AsyncContextManager", "AbstractContextManager", "AbstractAsyncContextManager"),
        *("KeysView", "ValuesView", "ItemsView", "Pattern", "Match", "IO"),
    }
)


def _generic_name(value: Any) -> str | None:
    """The typing generic a subscript's value names (``Optional``, ``typing.List``, ``list``), or None."""
    if value is None or value.type not in ("identifier", "attribute"):
        return None
    name = _text(value).rsplit(".", 1)[-1]
    return name if name in _TYPE_GENERICS else None


def _read_definition(node: Any, _store: bool) -> Iterator[Read]:
    name = node.child_by_field_name("name")
    for child in node.children:
        if child == name:
            continue
        if child.type == "parameters":
            yield from _param_reads(child)
        elif child.type == "argument_list":  # class bases / keywords
            yield from _call_args(child)
        else:
            yield from _reads(child, store=False)


def _read_lambda(node: Any, _store: bool) -> Iterator[Read]:
    params, body = node.child_by_field_name("parameters"), node.child_by_field_name("body")
    if params is not None:
        yield from _param_reads(params)
    if body is not None:
        yield from _reads(body, store=False)


def _read_assignment(node: Any, _store: bool) -> Iterator[Read]:
    left, right, ann = (node.child_by_field_name(f) for f in ("left", "right", "type"))
    if left is not None:
        # ``x += 1`` reads x; ``x = 1`` does not (but ``a.b = 1`` reads a)
        yield from _reads(left, store=(node.type == "assignment"))
        yield from _all_reads(_dunder_all_items(node))
    if ann is not None and right is not None and right.type == "string" and _text(ann).rsplit(".", 1)[-1] == "TypeAlias":
        yield from _type_strings(right)  # `OrderRef: TypeAlias = "Order"`: a forward reference
    for part in (ann, right):
        if part is not None:
            yield from _reads(part, store=False)


def _all_reads(items: list[Any]) -> Iterator[Read]:
    for item in items:
        entry = _string_value(item)
        if entry:
            yield Read(entry, _line(item), ALL)


def _read_binding(target_field: str) -> Reader:
    """A reader for a node whose *target_field* child is bound (``for x in``, ``as x``) and whose rest is read."""

    def read(node: Any, _store: bool) -> Iterator[Read]:
        """Reads of *node*'s children, with its *target_field* child read as a binding."""
        target = node.child_by_field_name(target_field)
        for child in node.children:
            yield from _reads(child, store=(child == target))

    return read


def _read_value(node: Any, _store: bool) -> Iterator[Read]:
    # ``k=v`` and ``(x := v)`` read only v
    value = node.child_by_field_name("value")
    if value is not None:
        yield from _reads(value, store=False)


def _read_call(node: Any, _store: bool) -> Iterator[Read]:
    fn, args = node.child_by_field_name("function"), node.child_by_field_name("arguments")
    if fn is not None:
        yield from _reads(fn, store=False)
        if args is not None:
            yield from _string_arg_reads(fn, args)
        if _computed_dispatch_on_self(fn) or _dispatch_through_local(node):
            yield Read("self.*", _line(fn), STRING)
    if args is not None:
        yield from _call_args(args) if args.type == "argument_list" else _reads(args, store=False)


def _computed_dispatch_on_self(fn: Any) -> bool:
    """``getattr(self, piece)`` called at once, inside a class, with a name that is neither a literal nor a literal
    prefix: a method dispatch by computed name (Django's ``Formatter.format``), which may reach any method of the
    reader's class family (stored as the empty prefix ``self.*``). Uncalled, it reads data, not a method."""
    return fn.type == "call" and _computed_getattr_on_self(fn)


def _dispatch_through_local(call: Any) -> bool:
    """The two-step form: ``handler = getattr(self, name, ...)`` assigned to a local that the same function calls
    (Django's ``View.dispatch``)."""
    parent = call.parent
    if parent is None or parent.type != "assignment" or parent.child_by_field_name("right") != call:
        return False
    left = parent.child_by_field_name("left")
    if left is None or left.type != "identifier" or not _computed_getattr_on_self(call):
        return False
    scope = _enclosing_function(call)
    return scope is not None and _calls_name(scope, _text(left))


def _enclosing_function(node: Any) -> Any:
    while (node := node.parent) is not None:
        if node.type in ("function_definition", "lambda"):
            return node
    return None


def _calls_name(scope: Any, name: str) -> bool:
    """Whether *scope* calls the bare name *name* somewhere."""
    stack = [scope]
    while stack:
        node = stack.pop()
        if node.type == "call" and _text(node.child_by_field_name("function")) == name:
            return True
        stack.extend(node.named_children)
    return False


def _computed_getattr_on_self(fn: Any) -> bool:
    """*fn* is ``getattr(self, piece[, default])`` inside a class, with *piece* neither a literal nor a literal
    prefix."""
    if _text(fn.child_by_field_name("function")) != "getattr":
        return False
    args = fn.child_by_field_name("arguments")
    positional = _positional(args) if args is not None and args.type == "argument_list" else []
    if len(positional) < 2 or not _is_self(positional[0]) or _string_value(positional[1]):
        return False
    return not _string_prefix(positional[1]) and _in_class(fn)


def _in_class(node: Any) -> bool:
    while (node := node.parent) is not None:
        if node.type == "class_definition":
            return True
    return False


def _string_arg_reads(fn: Any, args: Any) -> Iterator[Read]:
    fname = _text(fn).rsplit(".", 1)[-1] if fn.type in ("identifier", "attribute") else ""
    if fname in ("cast", "TypeVar") and args.type == "argument_list":
        yield from _type_string_args(fname, args)
    if fn.type == "identifier" and fname in _ATTR_STRING_FUNCS:
        yield from _attribute_string_arg(fname, args)
    if _text(fn) in _ALL_GROWERS:
        yield from _all_reads(_dunder_all_items(fn.parent))


def _type_string_args(fname: str, args: Any) -> Iterator[Read]:
    """``cast("Order", x)``, ``TypeVar("T", bound="Order")``: strings holding a type, as ruff / pyflakes read them."""
    positional = _positional(args)
    typed = positional[:1] if fname == "cast" else positional[1:]
    typed += [kw.child_by_field_name("value") for kw in args.named_children
              if kw.type == "keyword_argument" and _text(kw.child_by_field_name("name") or kw) == "bound"]
    for arg in typed:
        if arg is not None:
            yield from _type_strings(arg)


def _attribute_string_arg(fname: str, args: Any) -> Iterator[Read]:
    """``getattr(obj, "name")`` reads name; ``getattr(self, "do_" + cmd)`` reads every name with that prefix."""
    positional = _positional(args)
    if len(positional) < 2:
        return
    value = _string_value(positional[1])
    if value:
        yield Read(value, _line(positional[1]), STRING)
    elif fname in ("getattr", "hasattr"):  # setattr with a prefix creates names, reads none
        prefix = _string_prefix(positional[1])
        on_self = _is_self(positional[0])
        # one character is enough on self: getattr(self, "_" + style) reaches only methods, those of the reader's
        # class family when it sits in a class (dead_code scopes it)
        if prefix and (len(prefix) >= 2 or on_self):
            yield Read(f"{'self.' if on_self else ''}{prefix}*", _line(positional[1]), STRING)


def _positional(args: Any) -> list[Any]:
    return [a for a in args.named_children if a.type not in ("keyword_argument", "comment")]


def _read_targets(node: Any, store: bool) -> Iterator[Read]:
    if not store:
        yield from _read_children(node, False)
        return
    for child in node.named_children:
        yield from _reads(child, store=True)


def _read_string(node: Any, _store: bool) -> Iterator[Read]:
    # an f-string reads the names in its {interpolations}: `TAG = f"{PREFIX}-tag"` reads PREFIX (a module-level
    # constant read only this way was reported dead at main 81a8c9a); the literal text is not a read
    for child in node.named_children:
        if child.type == "interpolation":
            yield from _reads(child, store=False)


def _call_args(args: Any) -> Iterator[Read]:
    for child in args.named_children:
        yield from _reads(child, store=False)


def _param_reads(params: Any) -> Iterator[Read]:
    """Parameter defaults and annotations are reads; parameter names are not."""
    for p in params.named_children:
        if p.type == "identifier":
            continue
        for field in ("value", "type"):
            sub = p.child_by_field_name(field)
            if sub is not None:
                yield from _reads(sub, store=False)


#: The reader of each node type; any other node reads its children.
_READERS: dict[str, Reader] = {
    "identifier": _read_identifier,
    "attribute": _read_attribute,
    "import_statement": _read_import,
    "future_import_statement": _read_import,
    "import_from_statement": _read_import_from,
    "type": _read_annotation,
    "function_definition": _read_definition,
    "class_definition": _read_definition,
    "lambda": _read_lambda,
    "assignment": _read_assignment,
    "augmented_assignment": _read_assignment,
    "for_statement": _read_binding("left"),
    "for_in_clause": _read_binding("left"),
    "as_pattern": _read_binding("alias"),
    "named_expression": _read_value,
    "keyword_argument": _read_value,
    "call": _read_call,
    "string": _read_string,
    "subscript": _read_subscript,
    **dict.fromkeys(_TARGET_GROUPS, _read_targets),
    **dict.fromkeys(("global_statement", "nonlocal_statement", "comment", "keyword_identifier"), _read_nothing),
}


# -- TypeScript and JavaScript --------------------------------------------------------------------------------------------

#: Where a file names a member of any object, or what another module defines. A key, a field and a tag's attribute only declare a name.
#: ts_parser.py looks for these together with what else it wants from a file: a walk through the tree costs more than what is found.
NAMED = (
    "(member_expression property: (_) @name)",
    "(nested_identifier property: (_) @name)",
    "(nested_type_identifier name: (_) @name)",
    "(pair_pattern key: (property_identifier) @name)",
    "(shorthand_property_identifier_pattern) @name",  # ``const { total } = cart``
    "(subscript_expression index: [(string) (template_string)] @text)",
    # ``this["on" + kind]()``: every member whose name begins so may be meant
    "(subscript_expression index: (binary_expression left: (string) @start))",
    "(subscript_expression index: (binary_expression left: (binary_expression left: (string) @start)))",
    "(import_specifier name: (_) @name)",
    "(import_clause (identifier) @name)",  # often the name of the default export, and all that is known of a path that is not resolved
    "(export_statement source: (_)) @given_on",  # ``export { quote } from "./b"``: with its names in the pattern, each would stay open to the end
    # ``export { quote }`` alone uses nothing: who takes it has to name it. Nor does ``export { quote as default }``, see `_is_the_default`
    '((export_specifier name: (_) @name alias: (_) @as) (#not-eq? @as "default"))',
)
_BARE = frozenset({"identifier", "shorthand_property_identifier", "shorthand_property_identifier_pattern", "type_identifier"})
#: What gives a name to a definition or a variable, and the field that holds it ("" for any part).
_DECLARES = {
    "variable_declarator": "name", "function_declaration": "name", "generator_function_declaration": "name", "function_signature": "name",
    "class_declaration": "name", "abstract_class_declaration": "name", "interface_declaration": "name", "type_alias_declaration": "name",
    "enum_declaration": "name", "type_parameter": "name", "export_specifier": "alias", "required_parameter": "pattern",
    "optional_parameter": "pattern", "arrow_function": "parameter", "catch_clause": "parameter", "for_in_statement": "left",
    "assignment_pattern": "left", "pair_pattern": "value", "array_pattern": "", "rest_pattern": "", "object_pattern": "",
}  # fmt: skip


def names_read(
    tree: Tree, source: bytes, own: Mapping[str, bool], named: Mapping[str, list[Any]], kinds: Mapping[str, set[str]] = MappingProxyType({})
) -> tuple[dict[str, list[int]], dict[str, list[int]]]:
    """The names that a TypeScript or JavaScript file reads, as :func:`collect_name_reads` stores them for Python: the members of any
    object, what it imports, and what it defines itself. *own*: the names of its definitions, each with whether one of them stands inside
    a function. *kinds*: what each of these names means. *named*: what :data:`NAMED` finds in it. Which definition a name means is not
    asked: that keeps more alive, never less. And of each definition the lines where its name stands and uses nothing, ``export default
    Card``: a link to it from there is no use."""
    root = tree.root_node
    lines: dict[str, set[int]] = {}
    idle: dict[str, list[int]] = {}
    for node in named.get("name", ()):
        lines.setdefault((node.text or b"").decode("utf-8", errors="replace"), set()).add(node.start_point[0] + 1)
    for clause in (c for statement in named.get("given_on", ()) for c in statement.named_children if c.type == "export_clause"):
        for name in (one.child_by_field_name("name") for one in clause.named_children):
            if name is not None:
                lines.setdefault((name.text or b"").decode("utf-8", errors="replace"), set()).add(name.start_point[0] + 1)
    for node in chain(named.get("text", ()), named.get("start", ())):
        name = tsast.string_value(node) if node.parent is not None and node.parent.type == "subscript_expression" else None
        if name is None and (start := tsast.string_start(node)):  # stored as Python's computed names are: ``on*``, ``self.on*`` for its own class
            name = f"{'self.' if _on_this(node) else ''}{start}*"
        if name:
            lines.setdefault(name, set()).add(node.start_point[0] + 1)
    for name in [name for name in lines if "\\" in name]:  # ``cart.t\u006ftal``
        lines.setdefault(tsast.unescaped(name), set()).update(lines[name])
    # what a script defines a module can name, too: dead code looks for that (``_named_by_modules``), it is rare
    module = not is_script(root)
    bound: dict[int, set[str]] = {}
    for name, found in _bare_names(root, tree.language, source, own, module).items():
        if source[found[0].start_byte : found[0].end_byte] != found[0].text:
            continue  # a name that stands in the tree alone (pipeline/ts_recover.py)
        declared = {node.start_byte for node in found if declares(node)}
        hidden = len(declared) > 1 and own.get(name) is False  # a variable of a function may have the name, too
        unused = set[int]()
        for node in found:
            if node.start_byte in declared or _only_exports(node):
                continue
            if _uses_nothing(node, kinds.get(name, set())):
                unused.add(node.start_point[0] + 1)
                continue
            if not (hidden and _is_variable(node, name, bound)):
                lines.setdefault(name, set()).add(node.start_point[0] + 1)
        if unused := unused - lines.get(name, set()):
            idle[name] = sorted(unused)
    # a query gives its nodes in another order at each parse, and a graph is compared as it is written
    return {name: _kept(sorted(at)) for name, at in sorted(lines.items())}, dict(sorted(idle.items()))


def _kept(lines: list[int]) -> list[int]:
    """At most MAX_LINES_PER_NAME of the lines that read a name, the last one among them: a definition may name itself on more lines than
    that, and what reads it stands before or behind it."""
    return lines if len(lines) <= MAX_LINES_PER_NAME else [*lines[: MAX_LINES_PER_NAME - 1], lines[-1]]


def is_script(root: Any) -> bool:
    """Whether a file has no import and no export: what it defines at its top every other file of the page can name."""
    return not any(child.type in ("import_statement", "export_statement") for child in root.children)


def _only_exports(node: Any) -> bool:
    """``export { quote }``. With another name it stays a use: an import of that name may lead nowhere, and then nothing says ``quote``."""
    return node.parent.type == "export_specifier" and node.parent.child_by_field_name("alias") is None


_FUNCTIONS = frozenset({NodeKind.FUNCTION, NodeKind.COMPONENT, NodeKind.HOOK})


def _uses_nothing(name: Any, kinds: set[str]) -> bool:
    """Whether a name of the file's own stands in a line that is no use of it. *kinds*: what the name means here."""
    if not kinds or not kinds <= _FUNCTIONS | {NodeKind.CLASS}:
        return False
    return _is_the_default(name) or (kinds <= _FUNCTIONS and _only_gets_a_member(name))


def _is_the_default(node: Any) -> bool:
    """``export default Card``, ``export { Card as default }``. Who imports it has a link to the function or class, as to one that is written there."""
    alias = node.parent.child_by_field_name("alias") if node.parent.type == "export_specifier" else None
    if alias is not None:
        return alias.text == b"default"
    return node.parent.type == "export_statement" and any(child.type == "default" for child in node.parent.children)


def _only_gets_a_member(node: Any) -> bool:
    """``OldCard.displayName = "Card"``, as a statement. Of a function that says something about it and takes nothing from it; of another
    object it may be all that the code does with it: ``status.textContent = "ready"``."""
    whole = node
    while whole.parent.type == "member_expression" and whole.parent.child_by_field_name("object") == whole:
        whole = whole.parent
    to = whole.parent
    return whole is not node and to.type == "assignment_expression" and to.child_by_field_name("left") == whole and to.parent.type == "expression_statement"


def _on_this(index: Any) -> bool:
    while index.type != "subscript_expression":
        index = index.parent
    of = index.child_by_field_name("object")
    return of is not None and of.type == "this"


def shared_lines(root: Any) -> list[int]:
    """The lines on which a statement of the file ends and another begins (``function f() {} export default f``). Reads are kept by line, so
    there a definition's own line does not say that it reads itself."""
    statements = [child for child in root.children if child.type not in ("comment", "empty_statement")]
    return sorted({b.start_point[0] + 1 for a, b in pairwise(statements) if a.end_point[0] == b.start_point[0]})


def _bare_names(root: Any, grammar: Language, source: bytes, own: Collection[str], module: bool) -> dict[str, list[Any]]:
    """name -> where a file has it without an object before it: in a module the names of its own definitions, else every name."""
    out: dict[str, list[Any]] = {}
    if not module or len(own) > _MANY_NAMES:  # one walk through all names
        for node in QueryCursor(_bare_query(grammar)).captures(root).get("name", ()):
            if (name := _text(node)) in own or not module:
                out.setdefault(name, []).append(node)
        return out
    for name in filter(None, own):
        if found := list(places_of(name, root, source)):
            out[name] = found
    return out


def places_of(name: str, inside: Any, source: bytes) -> Iterator[Any]:
    """Where a file, or one node of it, has a name without an object before it. The text is searched, not the tree."""
    text = name.encode()
    start = source.find(text, inside.start_byte, inside.end_byte)
    while start >= 0:
        end = start + len(text)
        node = inside.descendant_for_byte_range(start, end)
        if node is not None and (node.start_byte, node.end_byte) == (start, end) and node.type in _BARE:
            yield node
        start = source.find(text, end, inside.end_byte)


#: Searching the text for each name is faster than a walk through all names while they are few: most files define fewer than ten.
_MANY_NAMES = 40


def _is_variable(node: Any, name: str, bound: dict[int, set[str]]) -> bool:
    """Whether a function or a block around a name binds it. *bound*: what each of them binds, worked out once for the file."""
    around = node.parent
    while around is not None and around.type != "program":
        if around.id not in bound:
            bound[around.id] = names_bound_by(around)
        if name in bound[around.id]:
            return True
        around = around.parent
    return False


def declares(node: Any) -> bool:
    """Whether a name stands there as the name of a definition or a variable."""
    field = _DECLARES.get(node.parent.type)
    return field == "" or (field is not None and node.parent.child_by_field_name(field) == node)


@functools.cache
def _bare_query(grammar: Language) -> Any:
    return Query(grammar, " ".join(f"({kind}) @name" for kind in _BARE))
