"""Python signatures and call sites: does a call still bind to the function it calls?

``Signature.parse`` reads the parameter text the parser stored on a node (``Node.parameters``); ``CallSite``
reads one call expression with :mod:`ast`. ``bind`` applies Python's own binding rules and returns the reasons
a call would raise ``TypeError`` (an empty list means it binds). What a spread (``*args`` / ``**kwargs``) holds nobody sees at the
call site, so there it says only what nothing in it could mend.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from functools import lru_cache

from pipeline.source import parse_python

# Decorators that keep the wrapped function's call signature. Any other decorator may change it (a CLI command
# decorator turns a function into an object called with no arguments), so binding is not checked.
SIGNATURE_KEEPING_DECORATORS = frozenset({
    "staticmethod", "classmethod", "abstractmethod", "abc.abstractmethod", "override", "typing.override",
    "typing_extensions.override", "functools.cache", "cache", "functools.lru_cache", "lru_cache",
    "functools.wraps", "contextlib.contextmanager", "contextmanager", "contextlib.asynccontextmanager",
    "asynccontextmanager", "final", "typing.final", "deprecated", "warnings.deprecated", "typing_extensions.deprecated",
})


@dataclass(frozen=True)
class Param:
    name: str
    kind: str  # posonly | pos | kwonly | varargs | varkw
    has_default: bool


@dataclass(frozen=True)
class Signature:
    params: tuple[Param, ...]

    @staticmethod
    @lru_cache(maxsize=4096)
    def parse(text: str | None) -> Signature | None:
        """Parse a stored parameter list such as ``(self, a, b: int = 1, *, c)``; None when it is not Python."""
        if not text:
            return None
        t = text.strip()
        if not t.startswith("("):
            t = f"({t})"
        try:
            mod = parse_python(f"def _f{t}: pass")
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return None
        fn = mod.body[0]
        if not isinstance(fn, ast.FunctionDef):
            return None
        a = fn.args
        out: list[Param] = []
        positional = [*a.posonlyargs, *a.args]
        n_def = len(a.defaults)
        first_default = len(positional) - n_def
        for i, arg in enumerate(positional):
            kind = "posonly" if i < len(a.posonlyargs) else "pos"
            out.append(Param(arg.arg, kind, i >= first_default))
        if a.vararg:
            out.append(Param(a.vararg.arg, "varargs", True))
        for arg, d in zip(a.kwonlyargs, a.kw_defaults):
            out.append(Param(arg.arg, "kwonly", d is not None))
        if a.kwarg:
            out.append(Param(a.kwarg.arg, "varkw", True))
        return Signature(tuple(out))

    def drop_first(self) -> Signature:
        """The signature as seen through an instance or a class (``self`` / ``cls`` bound)."""
        ps = list(self.params)
        if ps and ps[0].kind in ("posonly", "pos"):
            ps = ps[1:]
        return Signature(tuple(ps))

    @property
    def positional(self) -> list[Param]:
        return [p for p in self.params if p.kind in ("posonly", "pos")]

    @property
    def has_varargs(self) -> bool:
        return any(p.kind == "varargs" for p in self.params)

    @property
    def has_varkw(self) -> bool:
        return any(p.kind == "varkw" for p in self.params)

    def names(self) -> list[str]:
        return [p.name for p in self.params]

    def render(self) -> str:
        parts: list[str] = []
        seen_kwonly = False
        for p in self.params:
            if p.kind == "varargs":
                parts.append(f"*{p.name}")
                seen_kwonly = True
                continue
            if p.kind == "varkw":
                parts.append(f"**{p.name}")
                continue
            if p.kind == "kwonly" and not seen_kwonly:
                parts.append("*")
                seen_kwonly = True
            parts.append(p.name + ("=…" if p.has_default else ""))
        return "(" + ", ".join(parts) + ")"


@dataclass(frozen=True)
class CallSite:
    n_positional: int
    keywords: tuple[str, ...]
    star: bool  # *x spread
    dstar: bool  # **x spread
    line: int
    text: str = ""

    def render(self) -> str:
        return self.text


def bind(sig: Signature, call: CallSite) -> list[str]:
    """Reasons *call* would not bind to *sig* (Python's rules); [] when it binds, or would with something in its spreads.

    A ``*`` fills the places after the arguments that are written, one after the other: it stops at one that a keyword fills. A ``**``
    fills by name, so never a positional-only parameter; that one's name, written as a keyword, goes to ``**kwargs`` where there is one."""
    problems: list[str] = []
    positional = sig.positional
    names = {p.name: p for p in sig.params if p.kind in ("pos", "kwonly")}
    posonly = {p.name for p in sig.params if p.kind == "posonly"}
    if call.n_positional > len(positional) and not sig.has_varargs:
        problems.append(f"takes {len(positional)} positional argument(s) but {call.n_positional} were given")
    bound = {p.name for p in positional[: call.n_positional]}
    for kw in call.keywords:
        if kw in names:
            if kw in bound:
                problems.append(f"got multiple values for argument '{kw}'")
            bound.add(kw)
        elif not sig.has_varkw:
            if kw in posonly:
                problems.append(f"positional-only argument '{kw}' passed by keyword")
            else:
                problems.append(f"got an unexpected keyword argument '{kw}'")
    by_star = set()
    for p in positional[call.n_positional :] if call.star else ():
        if p.name in bound:
            break
        by_star.add(p.name)
    for p in sig.params:
        if p.has_default or p.kind in ("varargs", "varkw") or p.name in bound or p.name in by_star or (call.dstar and p.kind != "posonly"):
            continue
        problems.append(f"missing required {'keyword-only ' if p.kind == 'kwonly' else ''}argument '{p.name}'")
    return problems


def filled(sig: Signature, call: CallSite) -> set[str]:
    """The parameters that *call*, which binds to *sig*, gives something, or may with one of its spreads."""
    positional, names = [p.name for p in sig.positional], {p.name for p in sig.params if p.kind in ("pos", "kwonly")}
    found = set(positional if call.star else positional[: call.n_positional]) | (names if call.dstar else names.intersection(call.keywords))
    for p in sig.params:
        if p.kind == "varargs" and (call.star or call.n_positional > len(positional)):
            found.add(p.name)
        if p.kind == "varkw" and (call.dstar or not names.issuperset(call.keywords)):
            found.add(p.name)
    return found


def breaking_changes(old: Signature, new: Signature) -> list[str]:
    """How *new* can reject a call that *old* accepted (for public API and override checks)."""
    out: list[str] = []
    old_pos = [p.name for p in old.positional]
    new_pos = [p.name for p in new.positional]
    new_by_name = {p.name: p for p in new.params}
    for p in old.params:
        if p.kind in ("varargs", "varkw"):
            if not any(q.kind == p.kind for q in new.params):
                out.append(f"no longer accepts {'*' if p.kind == 'varargs' else '**'}{p.name}")
            continue
        q = new_by_name.get(p.name)
        if q is None:
            if not new.has_varkw:
                out.append(f"parameter '{p.name}' removed")
            continue
        if p.has_default and not q.has_default:
            out.append(f"parameter '{p.name}' lost its default")
        if p.kind in ("pos", "posonly") and q.kind == "kwonly":
            out.append(f"parameter '{p.name}' became keyword-only")
        if p.kind in ("pos", "kwonly") and q.kind == "posonly":
            out.append(f"parameter '{p.name}' became positional-only")
    old_names = {p.name for p in old.params}
    for q in new.params:
        if q.name not in old_names and not q.has_default and q.kind not in ("varargs", "varkw"):
            out.append(f"new required parameter '{q.name}'")
    common = [n for n in old_pos if n in new_pos]
    if common != [n for n in new_pos if n in old_pos]:
        out.append("positional parameters reordered")
    return out


@dataclass
class _FileCalls:
    calls: dict[int, list[tuple[ast.Call, str]]] = field(default_factory=dict)  # line -> [(call, callee name)]
    ok: bool = True
    lines: list[bytes] | None = None  # the file's lines, where a column in bytes is not one in characters

    def name_at(self, call: ast.Call, name: str) -> tuple[int, int]:
        """Where the called name begins, as a link of the graph says it (``call_at``)."""
        func = call.func
        line, column = func.lineno, func.col_offset
        if isinstance(func, ast.Attribute):  # the name ends the expression
            line, column = func.end_lineno or line, (func.end_col_offset or 0) - len(name.encode())
        return line, column if self.lines is None else len(self.lines[line - 1][:column].decode("utf-8", errors="replace"))


def _callee_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def index_calls(source: str) -> _FileCalls:
    """Every call expression of a Python file, by the line it starts on."""
    out = _FileCalls()
    try:
        tree = parse_python(source)
    except (SyntaxError, ValueError):
        out.ok = False
        return out
    out.lines = None if source.isascii() else source.encode("utf-8", errors="replace").split(b"\n")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _callee_name(node.func)
            if name:
                out.calls.setdefault(node.lineno, []).append((node, name))
    return out


def call_sites(
    index: _FileCalls, line: int, name: str | None, lines: list[str], at: tuple[int, int]
) -> list[tuple[CallSite, ast.Call]]:
    """The call that starts on *line* and has its name *at* that place: *name*, or any where that is None."""
    out = []
    for node, callee in index.calls.get(line, []):
        if name not in (None, callee) or index.name_at(node, callee) != at:
            continue
        star = any(isinstance(a, ast.Starred) for a in node.args)
        n_pos = sum(1 for a in node.args if not isinstance(a, ast.Starred))
        kws = tuple(k.arg for k in node.keywords if k.arg is not None)
        dstar = any(k.arg is None for k in node.keywords)
        text = lines[line - 1].strip() if 0 < line <= len(lines) else ""
        out.append((CallSite(n_pos, kws, star, dstar, line, text[:160]), node))
    return out


def decorator_base(d: str) -> str:
    d = d.strip().lstrip("@")
    return d.split("(", 1)[0].strip()
