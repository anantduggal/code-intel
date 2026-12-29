"""C calls (L3): every `name(args)` written in a function body, linked to the repository function the name resolves to.

C has one namespace for functions and a call names its callee directly, so a call resolves by name, as the
preprocessor and then the linker reach a definition from the calling file. What the file sees comes first: itself
and every header it includes, directly or through other headers (the include edges):
  file      a macro or function of the calling file (a `static` function is visible nowhere else);
  included  the one macro, or else `static inline` function, of a header the file includes. A macro the file sees
            wins over a function of the same name, since the name is replaced before the compiler sees it
            (`#define sdsfree hi_sdsfree`), unless it is taken back before (`#undef sdsfree`); a macro in a header
            the file does not include is never called;
  configured  of several the file sees (one macro in two `#if` branches), the one a default build compiles, read
            from the branches' conditions (cfamily_cond.py). If that is unknown (`__APPLE__` or `__linux__`), none.
Else the linker's choice among other files' non-`static` functions:
  unique    the only one of that name;
  declared  of several, the one whose file includes a header that declares the name and that the caller includes
            too: a file implements the prototypes it includes;
  sibling   else the one in the calling file's directory. Otherwise none: two programs of one repository (a server
            and its command-line client) may each define the name, and a guess would link the wrong one.
A macro is a node named `NAME!`, and `M(x)` is a call of it. Its expansion runs in the calling function, so the calls
its body makes are calls of that function too, resolved from the calling file, as the preprocessor pastes them there
(`luaC_barrierback(L, p, v)` calls `luaC_barrierback_`, through `luaC_objbarrierback`; `sdsfree(s)` calls
`hi_sdsfree`). Such an edge records the invoked macro as `via_macro`. A macro invoked inside another's body is
followed, but it is that body's call: the caller gets no edge to it (clang, too, puts that reference at the outer
macro's definition).
A name no repository function has (libc, a local function pointer) gets no edge, nor does a call through a pointer
(`L->f(x)`, `(*fp)(x)`): which function it reaches is decided at run time.
"""

from __future__ import annotations

import bisect
import re
from collections import Counter, defaultdict
from pathlib import PurePosixPath

from code_intel.constants import EdgeType, NodeKind
from code_intel.models import Edge, Node
from pipeline.languages.cfamily_cond import DefaultBuild, MacroDef
from pipeline.languages.cfamily_emit import _DEFINE_HEAD, ParsedFile, _core

_HEADER_SUFFIXES = frozenset({".h", ".hh", ".hpp", ".hxx", ".h++", ".inl"})
# each rule as the graph's shared resolution tiers name it (pipeline/invariants.py), and how sure a link by it is: the
# one definition a linker would reach is certain; one picked from several by folder is not
_TIER = {
    "file": "same_file",
    "included": "import_resolved",
    "unique": "import_resolved",
    "declared": "import_resolved",
    "configured": "import_resolved",
    "sibling": "global_fuzzy",
    # C++ (cfamily_cpp_calls.py): a name looked up through the caller's scopes; one of its overloads, by arity; a
    # method of a receiver's declared type; the one class with a method of that name
    "scope": "import_resolved",
    "overload": "import_resolved",
    "receiver": "receiver_method",
    "constructor": "import_resolved",
    "unique_method": "global_fuzzy",
    "dispatch": "override_dispatch",  # an override a call through its base's method may reach at run time
}
_CONFIDENCE = {
    "file": 1.0,
    "included": 1.0,
    "unique": 1.0,
    "declared": 0.9,
    "configured": 0.9,
    "sibling": 0.8,
    "scope": 1.0,
    "overload": 0.9,
    "receiver": 0.9,
    "constructor": 1.0,
    "unique_method": 0.7,
    "dispatch": 0.6,
}
_IDENTIFIER = re.compile(r"[A-Za-z_]\w*")
# a macro body's text: strings, characters and comments are blanked first; a call there is `name(` not written after
# `.`, `->` or `##` (a member through a pointer; a pasted name: `luaV_##op(`)
_LITERALS = re.compile(r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|/\*.*?\*/|//[^\n]*', re.DOTALL)
_BODY_CALL = re.compile(r"(?<![\w.>#])([A-Za-z_]\w*)\s*\(")
_NOT_CALLED = frozenset(
    {"if", "while", "for", "switch", "return", "sizeof", "defined", "_Alignof", "alignof", "typeof", "__typeof__"}
    | {"__attribute__", "_Generic", "__extension__", "__builtin_expect", "_Static_assert", "static_assert"}
)


def _is_macro(n: Node) -> bool:
    return bool((n.metadata or {}).get("macro"))


def _is_plain_cpp(n: Node) -> bool:
    meta = n.metadata or {}
    return (
        n.kind == NodeKind.FUNCTION
        and meta.get("language") == "cpp"
        and "::" not in (n.qualified_name or n.name)
        and not meta.get("static")
    )


class _Includes:
    """What a file sees: itself and each header it includes, directly or through other headers (the include edges). A
    source file compiled only inside the file including it also sees what that file sees: a fragment, which another
    file includes and whose functions are all `static`, so that nothing links to it (redis's ae.c includes
    ae_epoll.c). An amalgamation's parts (lua's onelua.c includes lapi.c) define functions other files link to, so a
    build compiles them on their own too, and they keep their own view."""

    def __init__(self, graph) -> None:
        files = {n.id: n.file_path for n in graph.iter_nodes() if n.kind == NodeKind.FILE}
        self._direct: dict[str, list[str]] = defaultdict(list)
        self._includers: dict[str, list[str]] = defaultdict(list)
        for e in graph.get_edges(edge_type=EdgeType.IMPORTS):
            if e.source_id in files and e.target_id in files:
                self._direct[files[e.source_id]].append(files[e.target_id])
                self._includers[files[e.target_id]].append(files[e.source_id])
        self._fragments = _fragments(graph, frozenset(self._includers))
        self._closures: dict[str, frozenset[str]] = {}

    def closure(self, path: str) -> frozenset[str]:
        if path not in self._closures:
            starts = self._compiled_within(path)
            seen, stack = set(starts), list(starts)
            while stack:
                for header in self._direct.get(stack.pop(), ()):
                    if header not in seen:
                        seen.add(header)
                        stack.append(header)
            self._closures[path] = frozenset(seen)
        return self._closures[path]

    def _compiled_within(self, path: str) -> list[str]:
        """``path``, and for a fragment the files it is compiled inside (up through an includer that is one too)."""
        out, stack = [path], [path]
        while stack:
            current = stack.pop()
            if current not in self._fragments:
                continue
            for includer in self._includers[current]:
                if includer not in out:
                    out.append(includer)
                    stack.append(includer)
        return out


def _fragments(graph, included: frozenset[str]) -> frozenset[str]:
    """The source files another file includes whose functions are all `static`. Only C's linkage is read: C++
    functions and methods count as linked (fmt's os.cc, which fmt.cc and a test both include, is a library file)."""
    linked: dict[str, list[bool]] = defaultdict(list)
    for n in graph.iter_nodes():
        if n.kind not in (NodeKind.FUNCTION, NodeKind.METHOD) or n.file_path not in included or _is_macro(n):
            continue
        if PurePosixPath(n.file_path).suffix not in _HEADER_SUFFIXES:
            meta = n.metadata or {}
            linked[n.file_path].append(meta.get("language") != "c" or bool(meta.get("exported")))
    return frozenset(path for path, flags in linked.items() if not any(flags))


class Functions:
    """The repository's functions and macros of one language, by name, and which of them a file can call. ``also_cpp``: those of C++
    outside of namespaces and classes, too, one of which C code means by a name that is no C function's. A Go function that is
    exported to C (cgo.py) counts in every language."""

    def __init__(self, graph, files: list[ParsedFile], language: str, *, also_cpp: bool = False) -> None:
        self.by_name: dict[str, list[Node]] = defaultdict(list)
        # name -> file -> its definitions: generated headers define one macro name a thousand times
        self._by_file: dict[str, dict[str, list[Node]]] = defaultdict(dict)
        self._offered: dict[str, list[Node]] = {}
        self.by_start: dict[tuple[str, int], str] = {}
        self._starts: dict[str, list[tuple[int, str]]] = defaultdict(list)  # each file's functions by first line
        self._end: dict[str, int] = {}
        self._for_c: set[str] = set()  # functions of other languages that C code can reach
        for n in graph.iter_nodes():
            if (n.metadata or {}).get("cgo_export") or (also_cpp and _is_plain_cpp(n)):
                self._for_c.add(n.id)
                self.by_name[n.name].append(n)
                self._by_file[n.name].setdefault(n.file_path, []).append(n)
            if (n.metadata or {}).get("language") != language:
                continue
            if n.kind == NodeKind.FUNCTION or (n.kind == NodeKind.CONSTANT and _is_macro(n)):
                self.by_name[n.name].append(n)
                self._by_file[n.name].setdefault(n.file_path, []).append(n)
            if n.kind == NodeKind.FUNCTION:
                self.by_start[(n.file_path, n.start_line or 0)] = n.id
                self._span(n)
        for starts in self._starts.values():
            starts.sort()
        self.includes = _Includes(graph)
        self.declared = _prototypes(files)
        self.build = DefaultBuild(self._macro_files(), self._macro_definitions())
        self._conditions: dict[tuple[str, str], bool | None] = {}
        self._body_calls: dict[str, list[str]] = {}
        self._expansions: dict[tuple[str, str], list[tuple[Node, str]]] = {}

    def _span(self, n: Node) -> None:
        if not _is_macro(n):
            self._starts[n.file_path].append((n.start_line or 0, n.id))
            self._end[n.id] = n.end_line or n.start_line or 0

    def holder(self, caller: str, path: str, line: int) -> str | None:
        """The function a call written at ``line`` is in: ``caller``, unless the grammar read the caller's body on past
        its real end (cfamily_emit's _recover_overrun), and then the function whose span holds the line."""
        if line <= self._end.get(caller, line):
            return caller
        starts = self._starts.get(path, [])
        i = bisect.bisect_right(starts, (line, "\U0010ffff")) - 1
        held = starts[i][1] if i >= 0 else None
        return held if held is not None and line <= self._end[held] else None

    def _macro_files(self) -> dict[str, list[str]]:
        """The files defining each macro name."""
        files: dict[str, list[str]] = defaultdict(list)
        for nodes in self.by_name.values():
            for n in filter(_is_macro, nodes):
                files[n.name].append(n.file_path)
        return files

    def _macro_definitions(self) -> dict[str, list[MacroDef]]:
        """Each macro name's definitions: file, `#if` conditions, and an object-like macro's replacement text (for
        the values a condition reads: `#if LUA_FLOAT_TYPE == LUA_FLOAT_DOUBLE`)."""
        defs: dict[str, list[MacroDef]] = defaultdict(list)
        for nodes in self.by_name.values():
            for n in filter(_is_macro, nodes):
                head = _DEFINE_HEAD.match((n.source or "").lstrip())
                body = _LITERALS.sub(" ", (n.source or "").lstrip()[head.end() :]).strip() if head and head.group(2) is None else None
                defs[n.name].append(MacroDef(n.file_path, tuple((n.metadata or {}).get("cfg", ())), body))
        return defs

    def body_calls(self, n: Node) -> list[str]:
        """Only the spellings are shared. Each expansion resolves them in its own file."""
        if n.id not in self._body_calls:
            self._body_calls[n.id] = self._read_calls(n)
        return self._body_calls[n.id]

    @staticmethod
    def _read_calls(n: Node) -> list[str]:
        """The names a macro's body calls, in order: a function-like macro's `name(..)`s, or the one name an object-like
        macro stands for (`#define sdsfree hi_sdsfree`: `sdsfree(s)` calls `hi_sdsfree`). None for a function."""
        if not _is_macro(n) or not n.source:
            return []
        head = _DEFINE_HEAD.match(n.source.lstrip())
        if head is None:
            return []
        body = _LITERALS.sub(" ", n.source.lstrip()[head.end() :]).strip()
        if head.group(2) is None:
            return [body] if _IDENTIFIER.fullmatch(body) else []
        params = set(re.findall(r"\w+", head.group(2)))
        return [m for m in _BODY_CALL.findall(body) if m not in params and m not in _NOT_CALLED]

    def expansion(self, macro: Node, path: str) -> list[tuple[Node, str]]:
        """What invoking ``macro`` in ``path`` calls through its body, with the rule that found each: macros within it
        followed, each once (a body naming itself, or a cycle through two names, ends there)."""
        key = (macro.id, path)
        if key not in self._expansions:
            reached: list[tuple[Node, str]] = []
            queue, seen = [macro], {macro.id}
            while queue:
                for name in self.body_calls(queue.pop()):
                    target, rule = self.resolve(name, path)
                    if target is not None and target.id not in seen:
                        seen.add(target.id)
                        reached.append((target, rule))
                        queue.append(target)
            self._expansions[key] = reached
        return self._expansions[key]

    @staticmethod
    def _linkable(n: Node) -> bool:
        """Whether a file that does not see it can still reach it: a function, not `static` (or `static` in a header,
        for a header whose includes the edges miss)."""
        exported = bool((n.metadata or {}).get("exported"))
        return not _is_macro(n) and (exported or PurePosixPath(n.file_path).suffix in _HEADER_SUFFIXES)

    def resolve(self, name: str, path: str, line: int | None = None) -> tuple[Node, str] | tuple[None, str]:
        """The function a call of ``name`` in ``path`` reaches, and the rule that found it (or why none did). ``line``: where the call
        stands, if a macro of its own file may be taken back above it."""
        if name not in self.by_name:
            return None, "not_a_repository_function"
        seen = self.seen(name, path, line)
        if seen:  # only the macros, if it sees one: the name is replaced before the compiler, and so the linker, sees it
            return self._one_seen([n for n in seen if _is_macro(n)] or seen, path)
        return self.from_another_file(name, path)

    def seen(self, name: str, path: str, line: int | None = None) -> list[Node]:
        """The definitions under one name that a file sees; not a macro that its header takes back itself (``#undef``), nor one of the
        file's own that is taken back above ``line``."""
        sees = self.includes.closure(path)
        found = (n for file, nodes in self._by_file.get(name, {}).items() if file in sees for n in nodes)
        return [
            n for n in found if (until := (n.metadata or {}).get("undef_line")) is None or (n.file_path == path and (line or 0) <= until)
        ]

    def offered(self, name: str) -> list[Node]:
        """The functions under one name that a file can reach without seeing them."""
        if name not in self._offered:
            self._offered[name] = [n for n in self.by_name.get(name, ()) if self._linkable(n) or n.id in self._for_c]
        return self._offered[name]

    def _one_seen(self, found: list[Node], path: str) -> tuple[Node, str] | tuple[None, str]:
        """Of the definitions under one name that a file sees: its own, else the one in a header it includes; of
        several (one name in two `#if` branches), the one a default build compiles."""
        own = [n for n in found if n.file_path == path]
        pick = own or found
        chosen = pick[0] if len(pick) == 1 else self._configured(pick, path)
        if chosen is not None:
            return chosen, "file" if own else ("included" if len(pick) == 1 else "configured")
        return (own[0], "file") if own else (None, "twins")

    def _configured(self, twins: list[Node], path: str) -> Node | None:
        """The definition a default build compiles (cfamily_cond.py): the one whose `#if` conditions can hold, or of
        several in one file the first whose conditions do, as an `#if`/`#elif` chain takes its first true branch."""
        live = [n for n in twins if self._holds(n, path) is not False]
        if len(live) == 1:
            return live[0]
        if live and len({n.file_path for n in live}) == 1:
            first = min(live, key=lambda n: n.start_line or 0)
            return first if self._holds(first, path) else None
        return None

    def _holds(self, n: Node, path: str) -> bool | None:
        """Whether all of a definition's `#if` conditions hold when ``path`` is compiled by default (None: unknown)."""
        key = (n.id, path)
        if key not in self._conditions:
            # a macro's own name in its conditions is read at its position, not yet defined (`#else` of
            # `#if defined(lua_assert)` defines lua_assert), and so are the definitions inside a condition's block
            conditions = tuple((n.metadata or {}).get("cfg", ()))
            self._conditions[key] = self.build.compiles(
                n.name if _is_macro(n) else None, conditions, self.includes.closure(path), n.file_path
            )
        return self._conditions[key]

    def from_another_file(self, name: str, path: str) -> tuple[Node, str] | tuple[None, str]:
        """Of the functions other files offer under one name: the only one, else the only one implementing a prototype
        the caller sees, else the only one beside the caller."""
        offered = self.offered(name)
        if len(offered) == 1:
            return offered[0], "unique"
        implementing = self._implementing(name, path, offered)
        if len(implementing) == 1:
            return implementing[0], "declared"
        folder = PurePosixPath(path).parent
        near = [n for n in offered if PurePosixPath(n.file_path).parent == folder]
        if len(near) == 1:
            return near[0], "sibling"
        return None, "ambiguous" if offered else "static_elsewhere"

    def _implementing(self, name: str, path: str, offered: list[Node]) -> list[Node]:
        """The definitions whose file includes a header that declares the name and that the caller includes too: a
        file implements the prototypes it includes (redis's server `debug.c` includes server.h, which declares
        `_serverAssert`; the command-line tools' `redisassert.c` defines it including no header of the repository)."""
        headers = self.declared.get(name, set()) & self.includes.closure(path)
        return [n for n in offered if headers & self.includes.closure(n.file_path)] if headers else []


def _outermost(root, kinds: frozenset[str]):
    """Each node of one of ``kinds`` that no other holds, in source order: at file scope, in `#if` or `extern "C"`
    blocks, or in a struct."""
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type in kinds:
            yield node
            continue
        stack.extend(reversed(node.named_children))


def function_bodies(root):
    """Each function definition in a file, with its body."""
    for node in _outermost(root, frozenset({"function_definition"})):
        body = node.child_by_field_name("body")
        if body is not None:
            yield node, body


def _prototypes(files: list[ParsedFile]) -> dict[str, set[str]]:
    """The headers declaring each function name, by a prototype outside any function body (`int f(void);`)."""
    declared: dict[str, set[str]] = defaultdict(set)
    for f in files:
        if PurePosixPath(f.path).suffix not in _HEADER_SUFFIXES:
            continue
        for node in _outermost(f.tree.root_node, frozenset({"declaration", "function_definition"})):
            for d in node.children_by_field_name("declarator") if node.type == "declaration" else ():
                core, nearest = _core(d)
                if core is not None and nearest is not None and nearest.type == "function_declarator":
                    declared[f.source[core.start_byte : core.end_byte].decode("utf-8", "replace")].add(f.path)
    return declared


def _named_calls(body):
    """Each `name(args)` in a body, as (name node, call node), in source order; calls inside arguments included."""
    stack = [body]
    while stack:
        node = stack.pop()
        if node.type == "call_expression":
            callee = node.child_by_field_name("function")
            if callee is not None and callee.type == "identifier":
                yield callee, node
        stack.extend(reversed(node.named_children))


class CallLinker:
    """Adds one language's CALLS edges, one per (caller, callee, line), and counts what each rule linked or left out."""

    def __init__(self, graph, functions: Functions, language: str) -> None:
        self.graph, self.functions, self.language = graph, functions, language
        self.stats: Counter = Counter()
        self._seen: set[tuple[str, str, int]] = set()

    def call(self, caller: str, name: str, path: str, line: int) -> None:
        """A C call of ``name`` written at ``line`` of ``path``."""
        target, rule = self.functions.resolve(name, path, line)
        self.link(caller, target, rule, path, line, name)

    def link(self, caller: str, target: Node | None, rule: str, path: str, line: int, name: str, expansion=None, at=None) -> None:
        """The edge to what a call of ``name`` resolved to, and, when that is a macro, to the calls its body makes:
        ``expansion`` when the caller's language resolved them (C++), else by C's rules. ``at``: line and column of the name, where
        they are known."""
        self.stats[rule] += 1
        if target is None:
            return
        self._edge(caller, target, rule, line, {"call_at": at} if at is not None else {})
        for inner, inner_rule in self.functions.expansion(target, path) if expansion is None else expansion:
            if not (inner.metadata or {}).get("macro"):  # a macro a body invokes is invoked there, not by the caller
                self.stats["in_a_macro_body"] += 1
                self._edge(caller, inner, inner_rule, line, {"via_macro": name})

    def dispatch(self, caller: str, override: Node, line: int, of: str) -> None:
        """The edge to an override a virtual call of ``of`` may reach (C++), marked with the method it overrides."""
        self.stats["dispatch"] += 1
        self._edge(caller, override, "dispatch", line, {"dispatch_of": of})

    def _edge(self, caller: str, target: Node, rule: str, line: int, extra: dict) -> None:
        if (caller, target.id, line) in self._seen:
            return
        self._seen.add((caller, target.id, line))
        meta = {"resolution_tier": _TIER[rule], "call_line": line, "source_line": line, "language": self.language, **extra}
        self.graph.add_edge(Edge(source_id=caller, target_id=target.id, type=EdgeType.CALLS, confidence=_CONFIDENCE[rule], metadata=meta))


def trace_calls(graph, files: list[ParsedFile], language: str, linker: CallLinker | None = None) -> dict[str, int]:
    """Add a CALLS edge for each call that resolves; return how many calls each rule linked or left out."""
    linker = linker or CallLinker(graph, Functions(graph, files, language), language)
    for f in files:
        for definition, body in function_bodies(f.tree.root_node):
            caller = linker.functions.by_start.get((f.path, definition.start_point[0] + 1))
            if caller is None:
                linker.stats["caller_not_a_node"] += 1
                continue
            for name, call in _named_calls(body):
                line = call.start_point[0] + 1
                holder = linker.functions.holder(caller, f.path, line)
                if holder is None:
                    linker.stats["outside_any_function"] += 1
                    continue
                linker.call(holder, f.source[name.start_byte : name.end_byte].decode("utf-8", "replace"), f.path, line)
    return dict(linker.stats)
