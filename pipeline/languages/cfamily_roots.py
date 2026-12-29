"""Dead-code roots for C (decision 0060): what keeps a C function alive when no traced call reaches it, and the uses of
a function that are not calls.

Dead code (pipeline/dead_code.py) calls a function dead when nothing alive calls it. A C program keeps what its linker
keeps: with each function in a section of its own and `--gc-sections`, the linker starts from the program's entry and
the symbols it must export, and keeps whatever they reference, by call or by address. The roots follow it:
- `main`, and a function marked `__attribute__((constructor))` or `destructor`, which the C runtime runs;
- a function that a language's runtime looks up by name in a library it loads (`PyInit_fast`, `Java_shop_Cart_total`);
- a library's API: a function declared with an export macro, one that expands to `extern`, `dllexport` or default
  visibility (lua's `LUA_API`, `LUALIB_API`), unless a definition of it hides the function (`LUAI_FUNC` is
  `visibility("internal")` on ELF). A non-`static` function with no such macro is not API: a program exports nothing;
- a function named at file scope: in a global's initializer (a table of callbacks), or in a non-C file that a source
  file includes (redis's command table, `commands.def`, which `commands.c` includes).
Uses that are not calls have a user, so they are recorded on it (`dead_code_refs`) and a dead user keeps nothing alive:
- a function named as a value in a body (`signal(SIGINT, handler)`, `{"assert", luaB_assert}` in a local table);
- a function a macro's body names when the macro is used in a body, pasted names included (`REGISTER_API(Alloc)`
  names `RM_Alloc`);
- each candidate of a call C's rules leave open: one name defined in two `#if` branches, or in several files (redis's
  `aeApiCreate` in `ae_epoll.c`, `ae_kqueue.c` and two more, which `ae.c` includes by platform). The build compiles one
  of them, and which one is not known here; a CALLS edge says "calls this", so it is not one.

The `dead_code_roots: False` flag that every C symbol is emitted with is removed from functions only, and only from
those a default build compiles (cfamily_cond.py). Macros, types and globals stay out of dead code: a macro use, a type's
use and a global's read are not CALLS edges.
"""

from __future__ import annotations

import posixpath
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from pathlib import PurePosixPath
from typing import Protocol

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline.languages.base import uses_are_resolved
from pipeline.languages.cfamily import _ALL_SUFFIXES
from pipeline.languages.cfamily_builds import Builds, Repo
from pipeline.languages.cfamily_calls import _BODY_CALL, _HEADER_SUFFIXES, _LITERALS, Functions, _is_macro, _outermost
from pipeline.languages.cfamily_emit import _DEFINE_HEAD, ParsedFile, _core
from pipeline.languages.cfamily_macros import object_macros
from pipeline.syntax_search import captures

_WORD = re.compile(r"[A-Za-z_]\w*")
_ARG_WORD = re.compile(f"({_WORD.pattern})")
_PASTED = re.compile(r"\w+(?:\s*##\s*\w+)+")  # `RM_ ## name`: one identifier once the arguments are in
_STRINGIFIED = re.compile(r"#\s*\w+")
_INCLUDE = re.compile(rb'(?m)^[ \t]*#[ \t]*include[ \t]*"([^"\n]+)"')
# an attribute the C runtime acts on, written out or through a macro (jemalloc's `JEMALLOC_ATTR(constructor)`)
_RUNTIME = re.compile(rb"\b(constructor|destructor)\b")
# functions something outside the program calls by name: the C runtime, Windows, a fuzzing engine
_ENTRIES = {
    "main": "main, where the program starts",
    "wmain": "wmain, where a Windows program starts",
    "WinMain": "WinMain, where a Windows program starts",
    "wWinMain": "wWinMain, where a Windows program starts",
    "DllMain": "DllMain, which Windows calls as it loads the library",
    "LLVMFuzzerTestOneInput": "LLVMFuzzerTestOneInput, which a fuzzing engine calls",
    "LLVMFuzzerInitialize": "LLVMFuzzerInitialize, which a fuzzing engine calls",
}
# functions a language's runtime looks up by name in a library it loads, named after what is loaded: Python's extension modules
# (https://docs.python.org/3/c-api/extension-modules.html) and Java's native methods (the JNI specification, chapter 2, "Resolving
# Native Method Names", and chapter 5, "Library and Version Management")
_LOOKED_UP = (
    (re.compile(r"Py(?:Init|ModExport)U?_\w+"), "which Python calls as it imports the extension module"),
    (re.compile(r"JNI_On(?:Load|Unload)(?:_\w+)?"), "which Java calls as it loads or unloads the library"),
    (re.compile(r"Java_\w+"), "a native method that Java calls"),
)
# what makes a macro written before a declaration hide the function, or export it
_HIDES = re.compile(rb'visibility\s*\(\s*"(?:hidden|internal)"|\bstatic\b')
_EXPORTS = re.compile(rb'dllexport|visibility\s*\(\s*"default"|\bextern\b')
_OPEN = frozenset({"twins", "ambiguous"})  # resolve()'s answers when several definitions may be the one the build has
_ALIAS_DEPTH = 8


class _Linkage:
    """What a macro written before a declaration says about the function: "api" (exported), "hidden", or nothing."""

    def __init__(self, sources: Iterable[bytes]) -> None:
        self.defs = object_macros(sources)
        self._kinds: dict[bytes, str | None] = {}

    def kind(self, name: bytes) -> str | None:
        if name not in self._kinds:
            bodies = list(self._expansions(name, 0))
            hides, exports = (any(p.search(b) for b in bodies) for p in (_HIDES, _EXPORTS))
            self._kinds[name] = "hidden" if hides else ("api" if exports else None)
        return self._kinds[name]

    def _expansions(self, name: bytes, depth: int) -> Iterator[bytes]:
        """Every body the macro may end up as, through macros defined as another macro (`LUALIB_API` is `LUA_API`)."""
        for body in self.defs.get(name, ()):
            if depth < _ALIAS_DEPTH and body in self.defs and re.fullmatch(rb"\w+", body):
                yield from self._expansions(body, depth + 1)
            else:
                yield body


class _Declarations:
    """Per function name, from every declaration and definition at file scope: the export macros it is declared with
    (and where), whether one hides it, the headers that declare it, and whether an attribute makes the C runtime run
    it. With the build files (cfamily_builds.py), which functions are roots."""

    def __init__(self, files: list[ParsedFile], builds: Builds, functions: Functions) -> None:
        self.linkage = _Linkage(f.original for f in files)
        self.builds = builds
        self.rel = {f.path: f.rel for f in files}
        self.api: dict[str, str] = {}
        self.hidden: set[str] = set()
        self.entry: dict[str, str] = {}
        self.headers: dict[str, set[str]] = defaultdict(set)
        for f in files:
            for node in _outermost(f.tree.root_node, frozenset({"declaration", "function_definition"})):
                for name, prefix, suffix in _function_declarations(f, node):
                    self._read(name, prefix, suffix, f.rel)
        # a directory with a program's `main` links programs: its shared objects (redis's TLS module) are not all of it
        mains = [n for n in functions.by_name.get("main", ()) if not _is_macro(n) and n.file_path in self.rel]
        self.main_dirs = {builds.nearest(self.rel[n.file_path]) for n in mains}

    def _read(self, name: str, prefix: bytes, suffix: bytes, rel: str) -> None:
        for word in re.findall(rb"[A-Za-z_]\w*", prefix):
            kind = self.linkage.kind(word)
            if kind == "hidden":
                self.hidden.add(name)
            elif kind == "api":
                self.api.setdefault(name, f"declared {word.decode()} in {rel}")
        attribute = _RUNTIME.search(prefix) or _RUNTIME.search(suffix)
        if attribute is not None:
            self.entry.setdefault(name, f"run by the C runtime ({attribute.group(1).decode()}), declared in {rel}")
        if PurePosixPath(rel).suffix in _HEADER_SUFFIXES:
            self.headers[name].add(rel)

    def root(self, n: Node) -> str | None:
        """Why a function is a root, in dead code's categories; None if it is not one. A C function says whether it is
        `exported`; a C++ one is, unless `static`."""
        meta = n.metadata or {}
        exported = bool(meta.get("exported", not meta.get("static")))
        if n.name in _ENTRIES and exported:
            return f"alive_entry: {_ENTRIES[n.name]}"
        looked_up = next((why for names, why in _LOOKED_UP if names.fullmatch(n.name)), None)
        # the name of a method holds its class, so a runtime does not find it
        if looked_up is not None and exported and n.kind == NodeKind.FUNCTION:
            return f"alive_entry: {n.name}, {looked_up}"
        if n.name in self.entry:
            return f"alive_entry: {self.entry[n.name]}"
        if not exported or n.name in self.hidden:
            return None
        if n.name in self.api:
            return f"alive_public_api: {self.api[n.name]}"
        return self._built(n)

    def _built(self, n: Node) -> str | None:
        """A function a library's installed header declares, or one a shared object exports."""
        for header in sorted(self.headers.get(n.name, ())):
            installer = self.builds.installer(header)
            if installer is not None:
                return f"alive_public_api: declared in {header}, which {installer} installs"
        rel = self.rel.get(n.file_path)
        home = self.builds.nearest(rel) if rel is not None else None
        shared = self.builds.shared(home) if home is not None and home not in self.main_dirs else None
        return f"alive_exported: exported by the shared object {shared} links" if shared is not None else None


def _function_declarations(f: ParsedFile, node) -> Iterator[tuple[str, bytes, bytes]]:
    """(name, the text before its declarator, the text after it) for each function a file-scope declaration or
    definition declares, from the file as written (export macros are rewritten away before parsing)."""
    declarators = (
        [node.child_by_field_name("declarator")] if node.type == "function_definition" else node.children_by_field_name("declarator")
    )
    for d in declarators:
        if d is None:
            continue
        core, nearest = _core(d)
        if core is None or nearest is None or nearest.type != "function_declarator":
            continue
        name = f.source[core.start_byte : core.end_byte].decode("utf-8", "replace")
        body = node.child_by_field_name("body")
        end = body.start_byte if body is not None else node.end_byte
        yield name, f.original[node.start_byte : d.start_byte], f.original[d.end_byte : end]


class _Uses:
    """The functions a name written in a file may stand for, as a use. Liveness needs "may use", not the "calls"
    of a CALLS edge, so every definition the file sees whose `#if` conditions may hold by default counts: both of
    lua.c's `setsignal`, the POSIX function and the `#define setsignal signal` of the other branch. Else the function
    C's rules link, or each candidate when they leave it open. A macro stands for what its body names."""

    def __init__(self, functions: Functions) -> None:
        self.functions = functions
        self.aliases = _aliases(functions)
        self.known = frozenset(functions.by_name) | frozenset(self.aliases)  # any other name stands for no function
        self.known_bytes = frozenset(name.encode() for name in self.known)
        # a macro whose body pastes (`RM_ ## name`): only there do a use's arguments change the names it stands for
        # (an argument's own identifiers are walked where it is written)
        macros = [n for nodes in functions.by_name.values() for n in nodes if _is_macro(n)]
        self.pasting = needs_arguments(macros)
        self._found: dict[tuple[str, str], list[Node]] = {}
        self._prepared: dict[str, _MacroBody] = {}
        self._expanded: dict[tuple[str, str, tuple[str, ...]], frozenset[str]] = {}
        self.plain: dict[str, dict[bytes, frozenset[str]]] = defaultdict(dict)

    def at(self, f: ParsedFile, ident, parent=None) -> Iterable[str]:
        """What an identifier written in a file may stand for; a use's arguments are read only for a pasting macro."""
        spelling = f.source[ident.start_byte : ident.end_byte]
        name = spelling.decode("utf-8", "replace")
        if name not in self.known:
            return ()
        if name in self.pasting:
            return self.of(name, f.path, _arguments(f, ident, parent))
        plain = self.plain[f.path]
        if spelling not in plain:
            plain[spelling] = frozenset(self.of(name, f.path))
        return plain[spelling]

    def of(self, name: str, path: str, args: tuple[str, ...] = (), depth: int = 0) -> set[str]:
        """``args``: the arguments when the name is called, which a macro's body may paste into a name."""
        out: set[str] = set()
        for n in self._definitions(name, path):
            if not _is_macro(n):
                out.add(n.id)
            elif depth < _ALIAS_DEPTH:
                out |= self._expansion(n, path, args, depth)
        return out

    def _definitions(self, name: str, path: str) -> list[Node]:
        key = (name, path)
        if key not in self._found:
            found = self._named(name, path) if name in self.functions.by_name else []
            aliased = [n for a in self.aliases.get(name, ()) if a in self.functions.by_name for n in self._named(a, path)]
            self._found[key] = found or [n for n in aliased if not _is_macro(n)]
        return self._found[key]

    def _named(self, name: str, path: str) -> list[Node]:
        """The definitions of one name a use in ``path`` may reach."""
        seen = self.functions.seen(name, path)
        if seen:
            return self._seen_or_linked(name, path, seen)
        target, rule = self.functions.from_another_file(name, path)
        if target is not None:
            return [target]
        return self.functions.offered(name) if rule in _OPEN else []

    def _seen_or_linked(self, name: str, path: str, seen: list[Node]) -> list[Node]:
        """Those the file sees whose `#if` may hold; and unless one surely does, another file's non-`static` function
        of that name too, which the linker supplies: fpconv.h defines an inline `fpconv_init` under
        `USE_INTERNAL_FPCONV` and else declares it, and fpconv.c defines it."""
        holds = [(n, self.functions._holds(n, path)) for n in seen]
        found = [n for n, h in holds if h is not False]
        if any(h is True for _, h in holds):
            return found
        sees = self.functions.includes.closure(path)
        return found + [n for n in self.functions.offered(name) if n.file_path not in sees]

    def _expansion(self, macro: Node, path: str, args: tuple[str, ...], depth: int) -> frozenset[str]:
        key = (macro.id, path, args)
        if key not in self._expanded:
            self._expanded[key] = frozenset()  # a macro that reaches itself again adds nothing more
            if macro.id not in self._prepared:
                self._prepared[macro.id] = _MacroBody(macro)
            uses = self._prepared[macro.id].uses(args)
            self._expanded[key] = frozenset(t for inner, given in uses for t in self.of(inner, path, given, depth + 1))
        return self._expanded[key]


def _aliases(functions: Functions) -> dict[str, list[str]]:
    """Name -> the object-like macros defined as that name: `#define PrintFunction luaU_print`, then
    `void PrintFunction(..) {..}`, defines `luaU_print`."""
    out: dict[str, list[str]] = defaultdict(list)
    for nodes in functions.by_name.values():
        for n in nodes:
            body = functions.body_calls(n) if _is_macro(n) and n.kind == NodeKind.CONSTANT else []
            if body:
                out[body[0]].append(n.name)
    return out


def _macro_uses(macro: Node, args: tuple[str, ...]) -> list[tuple[str, tuple[str, ...]]]:
    """The names a macro's body writes, its parameters replaced by the arguments of this use, each with the arguments
    the body passes it when it invokes it. Pasted names are joined (`RM_ ## name` with `Alloc` is `RM_Alloc`), and an
    invocation passes its own arguments on: jemalloc's `ITERATE_OVER_ALL_EVENTS` writes `E(tcache_gc, ..)`, and the
    `E` in force pastes `event##_new_event_wait`. Strings, characters, comments and stringified parameters are left
    out."""
    return _MacroBody(macro).uses(args)


class _MacroBody:
    """Prepare lexical uses once. Arguments may affect a paste here or in a nested invocation."""

    __slots__ = ("forwarded", "params", "pastes", "plain")

    def __init__(self, macro: Node) -> None:
        params, body = _definition(macro) or ([], "")
        self.params = params
        self.pastes = [re.split(r"\s*##\s*", m.group()) for m in _PASTED.finditer(body)]
        self.plain: list[tuple[str, tuple[str, ...]]] = [("".join(tokens), ()) for tokens in self.pastes]
        self.forwarded: list[tuple[int, list[list[str]]]] = []
        rest = _PASTED.sub(" ", body)
        for m in _WORD.finditer(rest):
            if m.group() in params:
                continue
            given = _invoked_with(rest, m.end())
            if params and given:
                pieces = [_ARG_WORD.split(arg) for arg in given]
                if any(token in params for part in pieces for token in part[1::2]):
                    self.forwarded.append((len(self.plain), pieces))
            self.plain.append((m.group(), given))
        if not any(t in params for tokens in self.pastes for t in tokens):
            self.pastes = []

    def uses(self, args: tuple[str, ...]) -> list[tuple[str, tuple[str, ...]]]:
        if not args or not (self.pastes or self.forwarded):
            return self.plain
        values = dict(zip(self.params, args, strict=False))
        out = self.plain.copy()
        for i, tokens in enumerate(self.pastes):
            out[i] = ("".join(values.get(t, t) for t in tokens), ())
        for i, pieces in self.forwarded:
            out[i] = (out[i][0], tuple("".join(values.get(t, t) if j % 2 else t for j, t in enumerate(part)) for part in pieces))
        return out


def _definition(macro: Node) -> tuple[list[str], str] | None:
    """A macro's parameters and its body, with strings, characters, comments and stringified parameters blanked."""
    text = (macro.source or "").lstrip()
    head = _DEFINE_HEAD.match(text)
    if head is None:
        return None
    params = [p.strip() for p in head.group(2)[1:-1].split(",")] if head.group(2) else []
    body = _STRINGIFIED.sub(" ", _LITERALS.sub(" ", text[head.end() :]).replace("##", "\0")).replace("\0", "##")
    return params, body


def _invoked_with(body: str, end: int) -> tuple[str, ...]:
    """The arguments of an invocation `NAME(a, b)` whose name ends at ``end``, before parameter substitution; none
    if no `(` follows."""
    rest = body[end:].lstrip()
    if not rest.startswith("("):
        return ()
    depth, args, current = 0, [], []
    for ch in rest:
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if depth == 0 or (depth == 1 and ch == ","):
            args.append("".join(current[1:] if not args else current).strip())
            current = []
            if depth == 0:
                break
            continue
        current.append(ch)
    return tuple(args)


def needs_arguments(macros: Iterable[Node]) -> frozenset[str]:
    """The macros whose uses' arguments change the names they stand for: those that paste (`##`), and those whose
    body invokes one of them, until no more are found."""
    bodies = {n.name: n.source or "" for n in macros}
    found = {name for name, body in bodies.items() if "##" in body}
    while True:
        more = {name for name, body in bodies.items() if name not in found and found.intersection(_BODY_CALL.findall(body))}
        if not more:
            return frozenset(found)
        found |= more


# a name, and a type's name: a macro used as a statement alone on its line (`ALL_EVENTS` with no `;`) parses as a type
_C_NAMES = frozenset({"identifier", "type_identifier"})
_DIRECTIVES = frozenset({"preproc_def", "preproc_function_def", "preproc_include", "preproc_call", "preproc_params"})
_CONDITIONS = frozenset({"preproc_if", "preproc_elif", "preproc_ifdef", "preproc_elifdef"})


def _uses_start(definition, body) -> int:
    """Where a definition's uses start: after its declarator, so a constructor's member initializers count
    (fmt's `: buffer<T>(grow, ..)` passes the static method `grow`)."""
    declarator = definition.child_by_field_name("declarator")
    return declarator.end_byte if declarator is not None else body.start_byte


_QUERIES: dict = {}  # per grammar


def _body_names(f: ParsedFile, definition, names: frozenset[str], known: frozenset[bytes], start: int) -> list:
    """Inside a function the grammar can collect all uses directly, including constructor initializers."""
    from tree_sitter import Query

    key = (f.tree.language, names)
    if key not in _QUERIES:
        _QUERIES[key] = Query(f.tree.language, "[" + " ".join(f"({kind})" for kind in sorted(names)) + "] @i")

    def uses(found):
        return [n for n in found if start <= n.start_byte < n.end_byte and f.source[n.start_byte : n.end_byte] in known]

    return captures(_QUERIES[key], definition, select=uses).get("i", [])


def _arguments(f: ParsedFile, ident, call) -> tuple[str, ...]:
    """The argument texts when the identifier is called (`REGISTER_API(Alloc)`), else none."""
    if call is None:
        call = ident.parent
    if call is None or call.type != "call_expression" or call.child_by_field_name("function") != ident:
        return ()
    arguments = call.child_by_field_name("arguments")
    named = arguments.named_children if arguments is not None else []
    return tuple(f.source[a.start_byte : a.end_byte].decode("utf-8", "replace").strip() for a in named)


class Uses(Protocol):
    """What a name written in a file may stand for, as function ids (C: `_Uses`; C++: cfamily_cpp_roots.py)."""

    known_bytes: frozenset[bytes]

    def at(self, f: ParsedFile, ident, parent=None) -> Iterable[str]: ...

    def of(self, name: str, path: str) -> Iterable[str]: ...


class Collector:
    """Walks every file once: uses in bodies become refs of the function, names at file scope become roots.
    ``by_start``: the function or method node defined at (path, first line)."""

    def __init__(
        self, by_start: dict[tuple[str, int], str], uses: Uses, read: Callable[[str], bytes], names: frozenset[str] = _C_NAMES
    ) -> None:
        self.uses, self.by_start, self.read, self.names = uses, by_start, read, names
        self.refs: dict[str, set[str]] = defaultdict(set)
        self.named: dict[str, str] = {}  # function id -> why a name at file scope keeps it

    def file(self, f: ParsedFile) -> None:
        self._identifiers(f)
        self._included_text(f)

    def _identifiers(self, f: ParsedFile) -> None:
        """Walk to the outermost function definitions in source order. In a generated table with #line
        the grammar can nest a level per row. Carry the parent and directive context down to each name:
        looking up a parent starts from the root again, even for a missing identifier."""
        stack = [(f.tree.root_node, None, False, True)]
        known = self.uses.known_bytes
        # Only C records argument-independent answers here. A pasted name must always see its arguments.
        plain = self.uses.plain[f.path] if isinstance(self.uses, _Uses) else None
        while stack:
            node, parent, directive, outside = stack.pop()
            kind = node.type
            if outside and kind == "function_definition":
                if (body := node.child_by_field_name("body")) is not None:
                    user = self.by_start.get((f.path, node.start_point[0] + 1))
                    if user is not None:
                        for ident in _body_names(f, node, self.names, known, _uses_start(node, body)):
                            targets = plain.get(f.source[ident.start_byte : ident.end_byte]) if plain is not None else None
                            self.refs[user].update(self.uses.at(f, ident) if targets is None else targets)
                    continue
                # As in function_bodies, only the outermost definition can own uses. A constructor
                # try block has no body field, so even a local class's methods stay at file scope.
                outside = False
            if not directive and kind in self.names and node.start_byte < node.end_byte:
                if f.source[node.start_byte : node.end_byte] in known and parent is not None:
                    self._at_file_scope(f, node, parent)
            if not node.named_child_count:
                continue
            directive = directive or kind in _DIRECTIVES
            # In an #if or #ifdef the branches themselves still contain uses.
            condition = (node.child_by_field_name("condition"), node.child_by_field_name("name")) if kind in _CONDITIONS else ()
            for child in reversed(node.named_children):
                stack.append((child, node, directive or child in condition, outside))

    def _at_file_scope(self, f: ParsedFile, ident, parent) -> None:
        if ident in (parent.child_by_field_name("declarator"), parent.child_by_field_name("name")):
            return  # a name being declared
        why = f"alive_reference: named at file scope, {f.rel}:{ident.start_point[0] + 1}"
        for target in self.uses.at(f, ident, parent):
            self.named.setdefault(target, why)

    def _included_text(self, f: ParsedFile) -> None:
        """A file that is not C but that the source includes (`#include "commands.def"`) is compiled as its text."""
        for m in _INCLUDE.finditer(f.original):
            spelled = m.group(1).decode("utf-8", "replace")
            if PurePosixPath(spelled).suffix in _ALL_SUFFIXES:
                continue
            beside = posixpath.normpath(posixpath.join(posixpath.dirname(f.rel), spelled))
            text = _LITERALS.sub(" ", (self.read(beside) or self.read(spelled)).decode("utf-8", "replace"))
            why = f"alive_reference: named in {spelled}, which {f.rel} includes"
            for word in set(_WORD.findall(text)):
                for target in self.uses.of(word, f.path):
                    self.named.setdefault(target, why)


def _judged(n: Node, language: str, functions: Functions) -> bool:
    """A function of the language that a default build compiles: one under an `#if` that may not hold (lmathlib's
    32-bit fallback, loadlib's Windows branch) is needed by some other build, so it is not judged."""
    meta = n.metadata or {}
    if n.kind != NodeKind.FUNCTION or not n.name or meta.get("language") != language or meta.get("macro") or meta.get("macro_made"):
        return False
    return functions._holds(n, n.file_path) is True


def add_roots(graph, files: list[ParsedFile], language: str, repo: Repo) -> dict[str, int]:
    """Write ``dead_code_root`` on the C functions that are roots and ``dead_code_refs`` on every user, and let
    functions into dead code; returns counts by kind."""
    functions = Functions(graph, files, language)
    declarations = _Declarations(files, builds_of(files, repo), functions)
    collector = Collector(functions.by_start, _Uses(functions), repo.read_source)
    for f in files:
        collector.file(f)
    return write(graph, collector, lambda n: _judged(n, language, functions), declarations.root)


def builds_of(files: list[ParsedFile], repo: Repo) -> Builds:
    return Builds({posixpath.dirname(f.rel) for f in files}, repo)


def write(graph, collector: Collector, judged: Callable[[Node], bool], root: Callable[[Node], str | None]) -> dict[str, int]:
    """The refs on every user (one a default build may skip uses things too, and dead code counts it alive), and on
    each judged function its root, if any, without the `dead_code_roots: False` that kept it out."""
    stats: dict[str, int] = defaultdict(int)
    files: set[str] = set()
    for n in graph.iter_nodes():
        meta = n.metadata if n.metadata is not None else {}
        targets = sorted(collector.refs.get(n.id, set()) - {n.id})
        if targets:
            meta["dead_code_refs"] = targets
            stats["users"] += 1
        if judged(n):
            meta.pop("dead_code_roots", None)
            reason = root(n) or collector.named.get(n.id)
            if reason is not None:
                meta["dead_code_root"] = reason
                stats[reason.split(":", 1)[0]] += 1
            stats["judged"] += 1
            files.add(n.file_path)
        if meta:  # every language's nodes pass here: one that had no metadata keeps none
            n.metadata = meta
    uses_are_resolved(graph, files)
    return dict(stats)
