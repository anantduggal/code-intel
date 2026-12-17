"""C calls (L3): every `name(args)` written in a function body, linked to the repository function the name resolves to.

C has one namespace for functions and a call names its callee directly, so a call resolves by name, the way the
linker reaches a definition from the calling file:
  file      a function defined in the calling file (a `static` one is visible nowhere else);
  unique    the one function of that name another file offers: a non-`static` definition, or a `static` one in a
            header (`static inline` helpers are defined in the headers that callers include);
  sibling   when several files offer one, the one in the calling file's directory. Otherwise none: two programs of
            one repository (a server and its command-line client) may each define the name, and a guess would link
            the wrong one.
A function-like macro is a function node named `NAME!`, and an invocation `M(x)` is a call of it, resolved the same
way. Its expansion runs in the calling function, so the calls written in its body are calls of that function too,
resolved from the calling file, as the preprocessor pastes them there (`luaC_barrierback(L, p, v)` calls
`luaC_barrierback_`, through `luaC_objbarrierback`). Such an edge records the invoked macro as `via_macro`. A macro
invoked inside another's body is followed, but it is that body's call: the caller gets no edge to it (clang, too, puts
that reference at the outer macro's definition).
A name no repository function has (libc, a local function pointer) gets no edge, nor does a call through a pointer
(`L->f(x)`, `(*fp)(x)`): which function it reaches is decided at run time.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from pathlib import PurePosixPath

from code_intel.constants import EdgeType, NodeKind
from code_intel.models import Edge, Node
from pipeline.languages.cfamily_emit import _DEFINE_HEAD, ParsedFile

_HEADER_SUFFIXES = frozenset({".h", ".hh", ".hpp", ".hxx", ".h++", ".inl"})
# each rule as the graph's shared resolution tiers name it (pipeline/invariants.py), and how sure a link by it is: the
# one definition a linker would reach is certain; one picked from several by folder is not
_TIER = {"file": "same_file", "unique": "import_resolved", "sibling": "global_fuzzy"}
_CONFIDENCE = {"file": 1.0, "unique": 1.0, "sibling": 0.8}
# a macro body's text: strings, characters and comments are blanked first; a call there is `name(` not written after
# `.`, `->` or `##` (a member through a pointer; a pasted name: `luaV_##op(`)
_LITERALS = re.compile(r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|/\*.*?\*/|//[^\n]*', re.DOTALL)
_BODY_CALL = re.compile(r"(?<![\w.>#])([A-Za-z_]\w*)\s*\(")
_NOT_CALLED = frozenset(
    {"if", "while", "for", "switch", "return", "sizeof", "defined", "_Alignof", "alignof", "typeof", "__typeof__"}
    | {"__attribute__", "_Generic", "__extension__", "__builtin_expect", "_Static_assert", "static_assert"}
)


class _Functions:
    """The repository's functions of one language, by name, and which of them other files can call."""

    def __init__(self, graph, language: str) -> None:
        self.by_name: dict[str, list[Node]] = defaultdict(list)
        self.by_start: dict[tuple[str, int], str] = {}
        for n in graph.iter_nodes():
            if n.kind == NodeKind.FUNCTION and (n.metadata or {}).get("language") == language:
                self.by_name[n.name].append(n)
                self.by_start[(n.file_path, n.start_line or 0)] = n.id
        self._expansions: dict[tuple[str, str], list[tuple[Node, str]]] = {}

    @staticmethod
    def body_calls(n: Node) -> list[str]:
        """The names a function-like macro's body calls, in order; none for a function, whose calls are traced."""
        if not (n.metadata or {}).get("macro") or not n.source:
            return []
        head = _DEFINE_HEAD.match(n.source.lstrip())
        if head is None:
            return []
        params = set(re.findall(r"\w+", head.group(2) or ""))
        body = _LITERALS.sub(" ", n.source.lstrip()[head.end() :])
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
    def _offered(n: Node) -> bool:
        """Whether a file other than its own can call it: not `static`, or `static` in a header."""
        return bool((n.metadata or {}).get("exported")) or PurePosixPath(n.file_path).suffix in _HEADER_SUFFIXES

    def resolve(self, name: str, path: str) -> tuple[Node, str] | tuple[None, str]:
        """The function a call of ``name`` in ``path`` reaches, and the rule that found it (or why none did)."""
        candidates = self.by_name.get(name)
        if not candidates:
            return None, "not_a_repository_function"
        own = [n for n in candidates if n.file_path == path]
        if own:
            return own[0], "file"
        return self._from_another_file(path, [n for n in candidates if self._offered(n)])

    @staticmethod
    def _from_another_file(path: str, offered: list[Node]) -> tuple[Node, str] | tuple[None, str]:
        """Of the functions other files offer under one name: the only one, else the only one beside the caller."""
        if len(offered) == 1:
            return offered[0], "unique"
        folder = PurePosixPath(path).parent
        near = [n for n in offered if PurePosixPath(n.file_path).parent == folder]
        if len(near) == 1:
            return near[0], "sibling"
        return None, "ambiguous" if offered else "static_elsewhere"


def _function_bodies(root):
    """Each function definition in a file, with its body: at file scope, or inside `#if` or `extern "C"` blocks."""
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "function_definition":
            body = node.child_by_field_name("body")
            if body is not None:
                yield node, body
            continue
        stack.extend(reversed(node.named_children))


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


class _Linker:
    """Adds one language's CALLS edges, one per (caller, callee, line), and counts what each rule linked or left out."""

    def __init__(self, graph, language: str) -> None:
        self.graph, self.language = graph, language
        self.functions = _Functions(graph, language)
        self.stats: Counter = Counter()
        self._seen: set[tuple[str, str, int]] = set()

    def call(self, caller: str, name: str, path: str, line: int) -> None:
        """A call of ``name`` written at ``line`` of ``path``, and, when it names a macro, the calls its body makes."""
        target, rule = self.functions.resolve(name, path)
        self.stats[rule] += 1
        if target is None:
            return
        self._edge(caller, target, rule, line, {})
        for inner, inner_rule in self.functions.expansion(target, path):
            if not (inner.metadata or {}).get("macro"):  # a macro a body invokes is invoked there, not by the caller
                self.stats["in_a_macro_body"] += 1
                self._edge(caller, inner, inner_rule, line, {"via_macro": name})

    def _edge(self, caller: str, target: Node, rule: str, line: int, extra: dict) -> None:
        if (caller, target.id, line) in self._seen:
            return
        self._seen.add((caller, target.id, line))
        meta = {"resolution_tier": _TIER[rule], "call_line": line, "source_line": line, "language": self.language, **extra}
        self.graph.add_edge(Edge(source_id=caller, target_id=target.id, type=EdgeType.CALLS, confidence=_CONFIDENCE[rule], metadata=meta))


def trace_calls(graph, files: list[ParsedFile], language: str) -> dict[str, int]:
    """Add a CALLS edge for each call that resolves; return how many calls each rule linked or left out."""
    linker = _Linker(graph, language)
    for f in files:
        for definition, body in _function_bodies(f.tree.root_node):
            caller = linker.functions.by_start.get((f.path, definition.start_point[0] + 1))
            if caller is None:
                linker.stats["caller_not_a_node"] += 1
                continue
            for name, call in _named_calls(body):
                text = f.source[name.start_byte : name.end_byte].decode("utf-8", "replace")
                linker.call(caller, text, f.path, call.start_point[0] + 1)
    return dict(linker.stats)
