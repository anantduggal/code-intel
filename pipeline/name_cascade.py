"""Name-keyed cascade for incremental builds.

The edge-keyed cascade re-resolves files that had edges INTO a changed file.
It cannot see files whose resolution should change although they had no such
edge:

- a file importing a module that did not exist before (the import was
  unresolved, so there was no edge);
- a file whose fuzzy (name-only) call becomes ambiguous because a second
  definition of that name appeared elsewhere (the edge points at the OLD
  definition's file, which did not change).

Both are keyed by a NAME whose set of definitions changed. This module finds
those names (definitions added, removed or changed in kind in the changed files,
module names of added or removed files, and names of directories the change
creates or empties) and the unchanged files whose text may bind any of them
(:class:`_Matcher`). The match is textual, a superset of
what can bind (an import line inside a string counts), which is safe: an extra
cascade file costs time, a missing one costs correctness. A bare call found in
the text is confirmed in the file's syntax, since ``name(`` in a string, a
comment or a ``def name(`` line is the commonest false match.

Only a module-scope definition can bind such a name: an import binds a module,
a function, a class or a constant, and a name-only call reaches only a
module-level function or class (pipeline/call_tracer.py, tier 4). A method is
reached through its class: a subclass (an INHERITS edge into the changed file),
an importer of the class (an IMPORTS edge), or a typed receiver (the type-source
cascade). Those files are in the edge-keyed cascade already, so methods, nested
definitions and class attributes change no name here. Counting them re-did every
file that mentions a common method name (``get``, ``update``) on each edit that
adds or removes one.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path

from code_intel.constants import BUILTIN_BLOCKLIST, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.call_tracer import import_bound_names
from pipeline.languages.of_file import is_python
from pipeline.parser import extract_file_symbols
from pipeline.py_imports import PyImport, imported_module, module_keys, records
from pipeline.source import python_tree, read_source_text

#: What an import or a bare call binds.
_DEF_KINDS = frozenset({NodeKind.FUNCTION, NodeKind.CLASS, NodeKind.CONSTANT, NodeKind.VARIABLE})

#: A module-scope definition as another file can bind it: its name and its kind.
Definition = tuple[str, NodeKind]


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _module_scope(node: Node) -> bool:
    """A definition at module scope: not a method, not a class attribute (``Cart.TAX``), not nested in a def."""
    return "." not in node.name and not (node.metadata or {}).get("nested_in")


def _definitions(nodes: Iterable[Node]) -> set[Definition]:
    """The non-dunder module-scope definitions among ``nodes``, with their kinds: what an import or a name-only call
    binds to.

    The kind is part of it because a resolver may take one kind and not another: the name-only tier indexes functions
    and classes, not constants, so ``RATE = 1`` becoming ``def RATE()`` gives every unimported bare ``RATE()`` a
    candidate under an unchanged name.
    """
    return {(n.name, n.kind) for n in nodes if n.kind in _DEF_KINDS and _module_scope(n) and not _is_dunder(n.name)}


def parsed_definitions(repo_path: Path, file_path: str) -> set[Definition]:
    """Definitions a build would extract from the Python file as it is now: the parser's own view, the graph's too.

    Like is compared with like, so a file whose definitions did not change has no changed names. A regex over the
    source used to stand in here. It also saw what was no node then, module-level assignments (``console = Console()``)
    and ``def`` lines in docstrings, so editing such a file re-did every file that mentions those names (59 of
    rich's 190 one-file edits; the files re-done beyond the edited one, summed over them all, 689 -> 4,091).
    """
    extracted = extract_file_symbols(repo_path, file_path)
    return _definitions(extracted[0]) if extracted is not None else set()


def graph_definitions(graph: KnowledgeGraph, files: set[str]) -> dict[str, set[Definition]]:
    """Definitions per file, read from the graph (the previous build's view)."""
    by_file: dict[str, list[Node]] = {f: [] for f in files}
    for node in graph.iter_nodes():
        if node.file_path in by_file:
            by_file[node.file_path].append(node)
    return {f: _definitions(nodes) for f, nodes in by_file.items()}


def module_names(path: str) -> set[str]:
    """Names an import of this file can use: the module stem, or the package for __init__.py."""
    p = Path(path)
    if p.suffix != ".py":
        return set()
    if p.stem == "__init__":
        return {p.parent.name} if p.parent.name else set()
    return {p.stem}


def _directories(path: str) -> Iterator[str]:
    """The directories holding ``path``, innermost first (``a/b/c.py``: ``a/b``, then ``a``)."""
    at = path.rfind("/")
    while at > 0:
        path = path[:at]
        yield path
        at = path.rfind("/")


def _held(files: Iterable[str]) -> Counter[str]:
    """How many of ``files`` each directory holds, at any depth."""
    return Counter(d for f in files for d in _directories(f))


def changed_directory_names(old_files: Iterable[str], added: Iterable[str], gone: Iterable[str]) -> set[str]:
    """Names of the directories a change creates or empties.

    Such a name can bind differently although no edited file is named like it. The import resolver takes ``extkit``
    as the repository's own once a top-level folder of that name holds any file, or a src/ or lib/ root holds it, and
    a namespace package (no ``__init__.py``) is only a directory: the first module of ``extkit/`` is ``zz_mod``. A
    directory that loses its last file and gains another in the same change counts too, a superset that costs time
    only. On this repository's last 400 commits, 5 created or emptied a directory.

    Args:
        old_files: Every file the previous build walked (its File nodes).
        added: Files the change adds (rename targets included).
        gone: Files the change removes (rename sources included).
    """
    before = _held(old_files)
    after = before - _held(gone)  # a Counter difference keeps positive counts only
    created = {d for d in _held(added) if not before[d]}
    emptied = {d for d in _held(gone) if not after[d]}
    names = {d.rsplit("/", 1)[-1] for d in created | emptied}
    return {n for n in names if n.isidentifier()}  # only an identifier can be imported (not ``safe-delete``, ``.github``)


@dataclass(frozen=True)
class ChangedNames:
    """The names a change can rebind elsewhere, by how another file can reach them."""

    definitions: frozenset[str] = frozenset()  # module-scope defs added, removed or changed in kind
    modules: frozenset[str] = frozenset()  # stems of added or removed files, created or emptied directories: any mention

    def __bool__(self) -> bool:
        return bool(self.definitions or self.modules)

    def __len__(self) -> int:
        return len(self.definitions | self.modules)


def changed_definition_names(
    old_by_file: dict[str, set[Definition]],
    repo_path: Path,
    present_files: Iterable[str],
    added_or_gone_files: Iterable[str],
    old_files: Iterable[str],
) -> ChangedNames:
    """Names whose definitions changed between the previous build and the working tree: added, removed, or kept
    under another kind.

    Args:
        old_by_file: Definitions per changed file in the previous build.
        repo_path: Repository root (current sources are read from disk and parsed as a build parses them).
        present_files: Changed files that exist now (added or modified, rename targets).
        added_or_gone_files: Files that were added, deleted or renamed (old and new path).
        old_files: Every file the previous build walked.
    """
    changed: set[str] = set()
    present = set(present_files)
    for f in set(old_by_file) | present:
        old = old_by_file.get(f, set())
        new = parsed_definitions(repo_path, f) if f in present else set()
        changed |= {name for name, _ in old ^ new}
    added_or_gone = set(added_or_gone_files)
    modules = {m for f in added_or_gone for m in module_names(f)}
    modules |= changed_directory_names(old_files, added_or_gone & present, added_or_gone - present)
    return ChangedNames(frozenset(changed), frozenset(modules))


#: What precedes an ``import`` that starts a statement: the logical line's start (after indentation) or ``;`` or ``:``
#: (``if TYPE_CHECKING: from m import name``), and ``from <module>`` for a from-import.
_GAP = r"(?:[ \t]|\\\r?\n)"  # a space, a tab or a line continuation
_IMPORT_HEAD = re.compile(rf"(?:^|[;:]){_GAP}*(?:from{_GAP}+(?:[.\w]|\\\r?\n)+{_GAP}+)?$", re.MULTILINE)  # ^: a line's start too


def _line_start(text: str, at: int) -> int:
    """Where the logical line holding ``at`` starts (physical lines ending in a backslash join the next)."""
    begin = text.rfind("\n", 0, at) + 1
    while begin >= 2 and text[begin - 2] == "\\":
        begin = text.rfind("\n", 0, begin - 1) + 1
    return begin


def _list_end(text: str, i: int) -> int:
    """The ``)`` closing the parenthesised import list opened at ``i``; a comment's ``)`` does not count."""
    while i < len(text) and text[i] != ")":
        i = text.find("\n", i) if text[i] == "#" else i + 1
        i = len(text) if i < 0 else i
    return i


def _logical_end(text: str, at: int) -> int:
    """The end of the logical line holding ``at`` (a line ending in a backslash runs on)."""
    end = text.find("\n", at)
    while end > 0 and text[end - 1] == "\\":
        end = text.find("\n", end + 1)
    return len(text) if end < 0 else end


def _statement_end(text: str, at: int) -> int:
    """The end of the import whose names start at ``at``: a parenthesised list's ``)``, else the logical line's end."""
    i = at
    while i < len(text) and text[i] in " \t":
        i += 1
    return _list_end(text, i) if i < len(text) and text[i] == "(" else _logical_end(text, at)


def _import_spans(text: str) -> Iterator[tuple[int, int]]:
    """The spans of the names each import statement of the file lists (found from its few ``import`` words)."""
    at = text.find("import")
    while at >= 0:
        after = at + len("import")
        word = (at == 0 or not (text[at - 1].isalnum() or text[at - 1] == "_")) and not (
            after < len(text) and (text[after].isalnum() or text[after] == "_")
        )
        if word and _IMPORT_HEAD.search(text, _line_start(text, at), at):
            yield after, _statement_end(text, after)
        at = text.find("import", after)


def _alternation(names: Iterable[str]) -> str:
    return "|".join(re.escape(n) for n in sorted(names))


def _is_word_char(c: str) -> bool:
    return c.isalnum() or c == "_"  # what ``\w`` matches in a str pattern


def _has_identifier(text: str, names: Iterable[str]) -> bool:
    """Whether any of ``names`` occurs in ``text`` as a whole identifier: one ``str.find`` scan per name."""
    for name in names:
        at = text.find(name)
        while at >= 0:
            end = at + len(name)
            if not ((at and _is_word_char(text[at - 1])) or (end < len(text) and _is_word_char(text[end]))):
                return True
            at = text.find(name, at + 1)
    return False


#: An identifier: a word that does not start with a digit.
_IDENTIFIER = re.compile(r"[^\W\d]\w*")


def _space_before(text: str, i: int) -> int:
    """Where the whitespace (and line continuations) ending at ``i`` starts."""
    while i > 0 and (text[i - 1].isspace() or text[i - 1] == "\\"):
        i -= 1
    return i


def _owner(text: str, start: int, end: int) -> str:
    """The identifier before the dot when the whole identifier ``text[start:end]`` is read as a member, ``owner.name``
    (whitespace allowed around the dot); else ""."""
    if end < len(text) and _is_word_char(text[end]):
        return ""
    dot = _space_before(text, start)
    if dot == 0 or text[dot - 1] != ".":
        return ""
    owner_end = _space_before(text, dot - 1)
    owner_start = owner_end
    while owner_start > 0 and _is_word_char(text[owner_start - 1]):
        owner_start -= 1
    return text[owner_start:owner_end]


def _member_after(text: str, end: int) -> str:
    """The identifier read as a member right after ``text[:end]`` (``.name``, whitespace allowed around the dot); else
    ""."""
    dot = _space_after(text, end)
    if dot >= len(text) or text[dot] != ".":
        return ""
    start = _space_after(text, dot + 1)
    stop = start
    while stop < len(text) and _is_word_char(text[stop]):
        stop += 1
    return text[start:stop]


def _space_after(text: str, i: int) -> int:
    """Where the whitespace (and line continuations) starting at ``i`` ends."""
    while i < len(text) and (text[i].isspace() or text[i] == "\\"):
        i += 1
    return i


def _found(text: str, word: str) -> Iterator[int]:
    """Every position of ``word`` in ``text``, whole or not: one ``str.find`` scan."""
    at = text.find(word)
    while at >= 0:
        yield at
        at = text.find(word, at + 1)


def _member_of_import(text: str, names: AbstractSet[str]) -> bool:
    """Whether ``text`` reads one of ``names`` as a member of an identifier its import statements bind: ``api.name``
    after ``import shop.api as api``, ``shop.api.name`` after ``import shop.api``, ``view_func=views.name``. Such a
    module may re-export the name from a changed module, and the file's own edges go to that module, which did not
    change. One scan per changed name or per bound identifier, whichever list is shorter."""
    owners = {m.group() for a, b in _import_spans(text) for m in _IDENTIFIER.finditer(text, a, b)}
    if len(names) <= len(owners):
        return any(_owner(text, at, at + len(name)) in owners for name in names for at in _found(text, name))
    return any(
        _member_after(text, at + len(owner)) in names
        for owner in owners
        for at in _found(text, owner)
        if at == 0 or not _is_word_char(text[at - 1])
    )


def _called_bare(text: str, name: str, call: re.Pattern[str]) -> bool:
    """Whether ``text`` calls ``name`` bare (``call`` matches ``name(``, whitespace allowed before the ``(``): no
    identifier character before it, and no dot (``x.name(...)`` calls an attribute)."""
    at = text.find(name)
    return at >= 0 and any(
        m.start() == 0 or not (_is_word_char(text[m.start() - 1]) or text[m.start() - 1] == ".") for m in call.finditer(text, at)
    )


@dataclass(frozen=True)
class GraphBindings:
    """How the previous graph says the unchanged files bind the changed definition names, as
    pipeline/import_resolver.py and pipeline/call_tracer.py resolve them.

    - ``importers``: files with an import of a changed name whose module may now resolve it differently. That is a
      changed module, or one that re-exports from one (a star import of it, or an import of a changed name from it,
      followed to the end of the chain). A module is matched by every dotted suffix of its path (``module_keys``), a
      superset of the resolver's exact match under any source root, and a relative import climbing above the root
      matches anything. ``import a.name.b`` counts wherever a changed name is a component.
    - ``recorded``: the files the graph holds import records for. Any other file's imports are read from its text.
    - ``bound``: the changed names each file binds itself, by a top-level def or class (tier 1) or a module-scope import
      (tier 2, or never matched by name). A bare call of one never reaches the name-only tier, so a definition of that
      name added or removed elsewhere cannot change it.
    - ``aliases``: the names a from-import gives a changed name, aliases of aliases included
      (``from .impl import helper as assist``). An import of ``assist`` resolves through ``helper``, so it counts as a
      changed name itself.
    """

    importers: frozenset[str] = frozenset()
    recorded: frozenset[str] = frozenset()
    bound: Mapping[str, frozenset[str]] = field(default_factory=dict)
    aliases: frozenset[str] = frozenset()

    @classmethod
    def of(cls, graph: KnowledgeGraph, names: ChangedNames, changed_files: AbstractSet[str]) -> GraphBindings:
        defs = names.definitions - names.modules
        recs: dict[str, list[PyImport]] = {}
        bound: dict[str, set[str]] = {}
        for node in graph.iter_nodes():
            own = _own_bindings(node, defs, recs)
            if own:
                bound.setdefault(node.file_path, set()).update(own)
        changed = set(changed_files)
        aliases = _aliases(recs, defs)  # a file binding an alias itself is not in ``bound``: it is matched, a superset
        bound_by_file = {f: frozenset(n) for f, n in bound.items()}
        return cls(_importers(recs, defs | aliases, changed), frozenset(recs), bound_by_file, aliases)


def _renames(rec: PyImport) -> Iterator[tuple[str, str]]:
    """(name, alias) of each name a from-import binds under another name."""
    if rec.get("style") != "import":
        yield from ((str(name), str(alias)) for name, alias in rec.get("names") or [] if alias and alias != name)


def _aliases(recs: Mapping[str, list[PyImport]], defs: AbstractSet[str]) -> frozenset[str]:
    """Every name a from-import binds to a changed name under another name, followed to a fixpoint: ``helper as
    assist``, then ``assist as aid``. Any module counts, a superset of the ones that re-export a changed module."""
    renames = {pair for rs in recs.values() for rec in rs for pair in _renames(rec)}
    found: set[str] = set()
    new = set(defs)
    while new:
        new = {alias for name, alias in renames if name in new} - found - defs
        found |= new
    return frozenset(found)


def _own_bindings(node: Node, defs: AbstractSet[str], recs: dict[str, list[PyImport]]) -> AbstractSet[str]:
    """The changed names ``node`` binds in its own file: a top-level def or class (the call tracer's same-file index),
    or, for a File, its module-scope imports. A Python File's import records are kept in ``recs``."""
    if node.kind == NodeKind.FILE:
        found = records(node) if is_python(node) else []
        if found:
            recs[node.file_path] = found
        return import_bound_names(node) & defs if found else frozenset()
    if node.kind in (NodeKind.FUNCTION, NodeKind.CLASS) and node.name in defs and _module_scope(node):
        return {node.name}
    return frozenset()


def _import_links(recs: Mapping[str, list[PyImport]], defs: AbstractSet[str]) -> tuple[list[tuple[str, str]], ...]:
    """(file, imported module) of each star import, of each from-import naming a changed name, and of each
    ``import a.b`` with a changed name among its components."""
    stars: list[tuple[str, str]] = []
    named: list[tuple[str, str]] = []
    components: list[tuple[str, str]] = []
    for f, rs in recs.items():
        for rec in rs:
            module = imported_module(f, rec)
            if rec.get("style") == "import":
                if not defs.isdisjoint((rec.get("module_path") or "").split(".")):
                    components.append((f, module))
            elif rec.get("is_star"):
                stars.append((f, module))
            elif any(pair[0] in defs for pair in rec.get("names") or []):
                named.append((f, module))
    return stars, named, components


def _may_name(module: str, keys: AbstractSet[str]) -> bool:
    """Whether an imported module may be one of ``keys``; a relative import climbing above the root ("") may be any."""
    return not module or module in keys


def _reexport_keys(changed: set[str], links: list[tuple[str, str]]) -> set[str]:
    """The module keys of the changed files and of every file re-exporting from them, chains followed to their end."""
    reach = set(changed)
    keys = {k for f in reach for k in module_keys(f)}
    while grown := {f for f, module in links if f not in reach and _may_name(module, keys)}:
        reach |= grown
        keys.update(k for f in grown for k in module_keys(f))
    return keys


def _importers(recs: Mapping[str, list[PyImport]], defs: AbstractSet[str], changed: set[str]) -> frozenset[str]:
    """Files importing a changed name from a changed module or a re-exporter of one (see :class:`GraphBindings`)."""
    stars, named, components = _import_links(recs, defs)
    keys = _reexport_keys(changed, [*stars, *named])
    return frozenset({f for f, module in named if _may_name(module, keys)} | {f for f, _ in components})


_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _calls_one_of(node: ast.AST, names: AbstractSet[str]) -> bool:
    """A bare call ``name(...)`` (a decorator call too), a bare decorator ``@name``, or a class pattern ``case name():``
    of one of ``names``."""
    if isinstance(node, ast.Call | ast.MatchClass):
        target = node.func if isinstance(node, ast.Call) else node.cls
        return isinstance(target, ast.Name) and target.id in names
    return isinstance(node, _DEFS) and any(isinstance(d, ast.Name) and d.id in names for d in node.decorator_list)


def _called_in_syntax(text: str, names: AbstractSet[str]) -> bool:
    """Whether the file's syntax holds a bare call or decorator of one of ``names``: the call tracer's name-only tier
    sees no other. A file Python cannot parse keeps the text's verdict, a superset."""
    try:
        tree = python_tree(text)
    except (SyntaxError, ValueError, RecursionError):
        return True
    return any(_calls_one_of(node, names) for node in ast.walk(tree))


def _means_a_module(text: str, stems: AbstractSet[str]) -> bool:
    """Whether the file's syntax names one of these modules where it can mean one: in an import, as a member of a name that an import binds
    (``shop.auth.login()`` after ``import shop``), or in a text that is a path (``import_module("shop.auth")``). A file Python cannot parse
    keeps the text's verdict, a superset."""
    try:
        tree = python_tree(text)
    except (SyntaxError, ValueError, RecursionError):
        return True
    nodes = list(ast.walk(tree))
    said = {id(node.value) for node in nodes if isinstance(node, ast.Expr)}  # a docstring, and any text that only stands there
    bound: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import | ast.ImportFrom):
            paths = [getattr(node, "module", None) or "", *(name.name for name in node.names)]
            if not stems.isdisjoint(part for path in paths for part in path.split(".")):
                return True
            bound.update((name.asname or name.name).partition(".")[0] for name in node.names)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in said:
            if not stems.isdisjoint(_PATH_PARTS.split(node.value)):
                return True
    return any(isinstance(node, ast.Attribute) and node.attr in stems and _root_of(node) in bound for node in nodes)


_PATH_PARTS = re.compile(r"[./\\:]")


def _root_of(node: ast.expr) -> str:
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else ""


@dataclass
class _Matcher:
    """Whether a file's text may resolve differently after the change.

    A module stem counts where the syntax can mean the module (:func:`_means_a_module`). A definition name counts only where another file can bind
    it: an import statement (``from m import name``, ``import a.name``); a member of an identifier the file's imports
    bind (``api.name``: a module that may re-export the name); or, for a name the call tracer may match by name alone
    (tier 4: not on its builtin blocklist), a bare call or decorator (``name(...)``, ``@name``). Heritage and types
    resolve a bare name only through the file itself or its imports (pipeline/type_names.TypeNames.resolve); any other
    ``x.name`` is a typed receiver, which the type-source cascade covers. A local variable, a parameter, a comment or a
    string that only reads like the name binds nothing.

    With :class:`GraphBindings` from the previous graph, an import counts only when its module may resolve the name
    differently now, and a bare call or decorator only when the file binds the name neither by a top-level definition
    nor by a module-scope import. A file the graph holds no import records for falls back to its text.

    Each test runs only when the ones before it found nothing, and each looks for one way to bind: a module stem as a
    whole identifier (``str.find``), confirmed in the syntax; the name inside the file's import statements, read from the graph or found from
    their few ``import`` words; the name after a dot whose owner those statements bind; and last a bare call as
    ``name(`` (one pattern per name, whose literal head lets the regex engine skip ahead; a ``\\b`` heading an
    alternation of every name makes it try each position of the text) or a decorator as ``@name``. A bare call or
    decorator found in the text is confirmed in the file's syntax tree (:func:`_called_in_syntax`), so only the files
    the text alone keeps are parsed.
    """

    names: ChangedNames
    bindings: GraphBindings | None = None

    def __post_init__(self) -> None:
        defs = self.names.definitions - self.names.modules
        callable_ = sorted(defs - BUILTIN_BLOCKLIST)
        self.stems = sorted(self.names.modules)
        self.members = frozenset(defs)
        self.imported = re.compile(r"\b(?:" + _alternation(defs) + r")\b") if defs else None
        self.callable = frozenset(callable_)
        self.calls = [(name, re.compile(re.escape(name) + r"\s*\(")) for name in callable_]
        self.decorators = re.compile(r"@[ \t]*(" + _alternation(callable_) + r")\b") if callable_ else None

    def __call__(self, text: str, path: str = "") -> bool:
        bound = self.bindings.bound.get(path, frozenset()) if self.bindings is not None else frozenset()
        return (
            (_has_identifier(text, self.stems) and _means_a_module(text, self.names.modules))
            or self._imports(text, path)
            or _member_of_import(text, self.members)
            or (self._bare_in_text(text, bound) and _called_in_syntax(text, self.callable - bound))
        )

    def _bare_in_text(self, text: str, bound: AbstractSet[str]) -> bool:
        return any(_called_bare(text, name, call) for name, call in self.calls if name not in bound) or (
            self.decorators is not None and any(m.group(1) not in bound for m in self.decorators.finditer(text))
        )

    def _imports(self, text: str, path: str) -> bool:
        if self.bindings is not None and path in self.bindings.recorded:
            return path in self.bindings.importers
        return self.imported is not None and any(self.imported.search(text, a, b) for a, b in _import_spans(text))


def files_mentioning(repo_path: Path, names: ChangedNames, candidates: Iterable[str], bindings: GraphBindings | None = None) -> set[str]:
    """Candidate files that may resolve differently after the change (:class:`_Matcher`): at most one read of each,
    none for a file whose import the graph already shows rebinds."""
    if not names:
        return set()
    if bindings is not None and bindings.aliases:
        names = ChangedNames(names.definitions | bindings.aliases, names.modules)
    matches = _Matcher(names, bindings)
    hits: set[str] = set()
    for f in candidates:
        if not (bindings is not None and f in bindings.importers) and not _reads_as_match(matches, repo_path, f):
            continue
        hits.add(f)
    return hits


def _reads_as_match(matches: _Matcher, repo_path: Path, path: str) -> bool:
    try:
        text = read_source_text(repo_path / path, errors="replace")
    except OSError:
        return False
    return matches(text, path)
