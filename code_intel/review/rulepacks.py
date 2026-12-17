"""Framework rule packs: a framework's own documented rules, checked on the lines a change adds.

Each rule is a ``RulePack`` entry in :mod:`code_intel.review.libraries` (its data and its docs link) and a check here,
found by the entry's key. A pack runs only when the repository imports the framework (an external module of that
top-level name in the HEAD graph) and is not that framework itself. Names are resolved through each file's imports,
so an alias counts and a local name of the same spelling does not. Every finding sits on a line the change added,
cites the rule's docs, and names the framework only through the entry's import name. Test files are not checked.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from code_intel.constants import NodeKind
from code_intel.review.checks import Context, is_test_path
from code_intel.review.contracts import dotted, file_imports, own_packages, resolve
from code_intel.review.libraries import RULE_PACKS, RulePack
from code_intel.review.model import Evidence, Finding

# where a repository declares its dependencies, root first
_DEP_FILES = (
    "pyproject.toml",
    "setup.cfg",
    "setup.py",
    "Pipfile",
    "requirements.txt",
    "requirements/base.txt",
    "requirements/main.txt",
    "requirements/prod.txt",
    "requirements/production.txt",
)
# ``lib>=2`` / ``lib[extra]==1.10`` / ``lib<2`` (pip), ``lib = "^2.5"`` (Poetry)
_PIN = r"(?:\s*(?:\[[^\]]*\])?\s*(>=|==|~=|<=|<|>)\s*|\s*=\s*\"\^?)(\d+)"
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_Function = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True)
class _File:
    """One changed, non-test Python file at HEAD: its tree, its imports and the lines the change added."""

    path: str
    tree: ast.Module
    imports: dict[str, str]
    added: set[int]

    def uses(self, library: str) -> bool:
        """Whether the file imports anything from *library*."""
        return any(target.split(".", 1)[0] == library for target in self.imports.values())

    def name_of(self, node: ast.AST) -> str:
        """The dotted name an expression resolves to through the file's imports ("" if no import binds it)."""
        return resolve(self.imports, dotted(node.func if isinstance(node, ast.Call) else node))


def check_framework_rules(ctx: Context) -> list[Finding]:
    """Every enabled pack's findings on the change's added lines."""
    files = list(_changed_files(ctx))
    return [f for pack in enabled_packs(ctx) for f in _CHECKS[pack.key](ctx, pack, files)] if files else []


def enabled_packs(ctx: Context) -> list[RulePack]:
    """The packs whose framework the repository imports and is not."""
    imported = {_root(n.name) for n in ctx.hix.nodes.values() if n.kind == NodeKind.EXTERNAL_MODULE}
    own = own_packages(ctx)
    return [p for p in RULE_PACKS if p.library in imported and p.library not in own]


def _root(module: str) -> str:
    return module.split("/", 1)[0].split(".", 1)[0]


def _changed_files(ctx: Context) -> Iterator[_File]:
    for path, added in sorted(ctx.added_by_file.items()):
        if not path.endswith(".py") or is_test_path(path) or not added:
            continue
        lines = ctx.head.lines(path)
        try:
            tree = ast.parse("\n".join(lines))
        except (SyntaxError, ValueError):
            continue
        yield _File(path, tree, file_imports(lines), added)


def _functions(node: ast.AST) -> Iterator[_Function]:
    return (n for n in ast.walk(node) if isinstance(n, _FUNCTIONS))


def _calls_in(node: ast.AST) -> Iterator[ast.Call]:
    return (n for n in ast.walk(node) if isinstance(n, ast.Call))


def _finding(ctx: Context, pack: RulePack, f: _File, line: int, title: str, message: str, fix: str) -> Finding:
    return Finding(
        rule="framework-rule",
        severity="warning",
        confidence=0.8,
        title=f"{pack.library}: {title}",
        message=f"{message} ({pack.source})",
        path=f.path,
        line=line,
        side="RIGHT",
        evidence=[
            Evidence(
                f.path, line, "added line", ctx.head.line(f.path, line).strip(), "RIGHT", f"rule pack {pack.key} ({pack.library})", True
            )
        ],
        facts={"pack": pack.key, "library": pack.library, "source": pack.source},
        suggestion=fix,
        tags=[pack.key],
    )


# -- workflow determinism -------------------------------------------------------------------------------------------


def _workflow_determinism(ctx: Context, pack: RulePack, files: list[_File]) -> list[Finding]:
    """A call in a workflow class (decorated with the pack's marker) whose result differs between a run and its
    replay: the clock, random numbers, new ids."""
    return [
        _finding(
            ctx,
            pack,
            f,
            call.lineno,
            f"`{name}` in workflow code is not deterministic",
            f"Workflow code is replayed; `{name}` returns a different value on replay.",
            f"Use {instead} here, or move the call into an activity.",
        )
        for f in files
        for call, name, instead in _nondeterministic_calls(f, pack)
    ]


def _nondeterministic_calls(f: _File, pack: RulePack) -> Iterator[tuple[ast.Call, str, str]]:
    for cls in (n for n in ast.walk(f.tree) if isinstance(n, ast.ClassDef) and _decorated(n, f, pack.marker)):
        for call in _calls_in(cls):
            name = f.name_of(call) if call.lineno in f.added else ""
            instead = _replacement(pack, name) if name else None
            if instead is not None:
                yield call, name, instead


def _replacement(pack: RulePack, name: str) -> str | None:
    """What the pack says to use instead of *name* (a key ending in "." covers a whole module)."""
    return next((use for key, use in pack.names.items() if name == key or (key.endswith(".") and name.startswith(key))), None)


def _decorated(node: ast.ClassDef | _Function, f: _File, marker: str) -> bool:
    return any(f.name_of(d) == marker for d in node.decorator_list)


# -- lifespan events ------------------------------------------------------------------------------------------------


def _lifespan_events(ctx: Context, pack: RulePack, files: list[_File]) -> list[Finding]:
    """A startup / shutdown handler registered with a method the docs deprecate, in a file that imports the framework."""
    return [
        _finding(
            ctx,
            pack,
            f,
            dec.lineno,
            f"`{method}` is deprecated",
            f"`{method}` handlers are deprecated; startup and shutdown code belongs in a lifespan.",
            f"Move this into {pack.names.get(method, 'a lifespan')}.",
        )
        for f in files
        if f.uses(pack.library)
        for dec, method in _method_decorators(f, pack.methods)
    ]


def _method_decorators(f: _File, methods: frozenset[str]) -> Iterator[tuple[ast.Call, str]]:
    """Decorator calls on added lines whose method is one of *methods* (``@app.on_event(...)``)."""
    for fn in _functions(f.tree):
        for dec in fn.decorator_list:
            if not isinstance(dec, ast.Call) or dec.lineno not in f.added:
                continue
            method = dotted(dec.func).rsplit(".", 1)[-1]
            if method in methods:
                yield dec, method


# -- yield dependency cleanup ---------------------------------------------------------------------------------------


def _yield_dependency_cleanup(ctx: Context, pack: RulePack, files: list[_File]) -> list[Finding]:
    """A dependency function (passed to the pack's marker, ``Depends``, in the same file) that yields outside a
    ``try`` with ``finally``: its cleanup does not run when the request fails."""
    out = []
    for f in files:
        deps = _dependency_names(f, pack.marker)
        for fn in (n for n in _functions(f.tree) if n.name in deps):
            out += [
                _finding(
                    ctx,
                    pack,
                    f,
                    y.lineno,
                    f"dependency `{fn.name}` yields outside try/finally",
                    "Only a `finally` makes sure the exit code after the yield runs whether or not the request raised.",
                    "Wrap the yield in try: ... finally: and do the cleanup in finally.",
                )
                for y in _unprotected_yields(fn)
                if y.lineno in f.added or fn.lineno in f.added
            ]
    return out


def _dependency_names(f: _File, marker: str) -> set[str]:
    """Names passed as the first argument of the marker (``Depends(get_db)``) anywhere in the file."""
    return {dotted(c.args[0]) for c in _calls_in(f.tree) if c.args and f.name_of(c) == marker}


def _unprotected_yields(fn: _Function) -> list[ast.Yield]:
    protected = {
        id(y)
        for t in ast.walk(fn)
        if isinstance(t, ast.Try) and t.finalbody
        for stmt in t.body
        for y in ast.walk(stmt)
        if isinstance(y, ast.Yield)
    }
    return [y for y in ast.walk(fn) if isinstance(y, ast.Yield) and id(y) not in protected]


# -- enqueue in a transaction ---------------------------------------------------------------------------------------


def _enqueue_in_transaction(ctx: Context, pack: RulePack, files: list[_File]) -> list[Finding]:
    """A task enqueued inside an open transaction (a ``with`` block of the pack's marker, or before the enclosing
    function's own ``commit()``): the task can run before the commit and miss the data it is about."""
    return [
        _finding(
            ctx,
            pack,
            f,
            call.lineno,
            f"task enqueued {where}",
            "The worker can run the task before the transaction commits, and not see this change.",
            "Enqueue it once the transaction has committed (an on-commit hook), not inside it.",
        )
        for f in files
        if f.uses(pack.library)
        for fn in _functions(f.tree)
        for call, where in _open_transaction_enqueues(fn, f, pack)
    ]


def _open_transaction_enqueues(fn: _Function, f: _File, pack: RulePack) -> Iterator[tuple[ast.Call, str]]:
    in_block = _calls_in_blocks(fn, f, pack.marker)
    commits = [c.lineno for c in _calls_in(fn) if dotted(c.func).endswith(".commit")]
    for call in _enqueues(fn, pack.methods):
        if call.lineno not in f.added:
            continue
        if id(call) in in_block:
            yield call, "inside a transaction block"
        elif any(line > call.lineno for line in commits):
            yield call, "before this function commits"


def _calls_in_blocks(fn: _Function, f: _File, marker: str) -> set[int]:
    """Ids of the calls inside a ``with`` block whose context manager is the marker (``transaction.atomic()``)."""
    blocks = [
        w for w in ast.walk(fn) if isinstance(w, ast.With | ast.AsyncWith) and any(f.name_of(i.context_expr) == marker for i in w.items)
    ]
    return {id(c) for w in blocks for c in _calls_in(w)}


def _enqueues(fn: _Function, methods: frozenset[str]) -> Iterator[ast.Call]:
    """Calls of an enqueue method, except inside a lambda (an on-commit hook runs it after the commit)."""
    deferred = {id(c) for lam in ast.walk(fn) if isinstance(lam, ast.Lambda) for c in _calls_in(lam)}
    return (c for c in _calls_in(fn) if isinstance(c.func, ast.Attribute) and c.func.attr in methods and id(c) not in deferred)


# -- pydantic major version -----------------------------------------------------------------------------------------


def _pydantic_major(ctx: Context, pack: RulePack, files: list[_File]) -> list[Finding]:
    """An API of the other major version than the one the repository declares: one deprecated in the new major
    (``names`` value: its replacement) in a repository on the new one, or one only the new major has (value "") in a
    repository on the old one."""
    major = declared_major(ctx, pack.library)
    return [_major_finding(ctx, pack, f, line, name, major) for f in files for line, name in _other_major_uses(f, pack, major)]


def _other_major_uses(f: _File, pack: RulePack, major: int) -> Iterator[tuple[int, str]]:
    """(line, name) for each added use of an API the declared major does not offer as current."""
    seen = set()
    for node in (n for n in ast.walk(f.tree) if isinstance(n, ast.Name | ast.Attribute)):
        name = f.name_of(node) if node.lineno in f.added else ""
        if _wrong_major(pack, name, major) and (node.lineno, name) not in seen:
            seen.add((node.lineno, name))
            yield node.lineno, name


def _wrong_major(pack: RulePack, name: str, major: int) -> bool:
    """A name deprecated in the new major, in a repository on it; or one only the new major has, on the old one."""
    if name not in pack.names:
        return False
    return major >= 2 if pack.names[name] else major == 1


def _major_finding(ctx: Context, pack: RulePack, f: _File, line: int, name: str, major: int) -> Finding:
    instead = pack.names[name]
    if instead:
        return _finding(
            ctx,
            pack,
            f,
            line,
            f"`{name}` is deprecated in version {major}",
            f"The repository declares {pack.library} {major}; `{name}` is the version 1 API.",
            f"Use `{instead}`.",
        )
    return _finding(
        ctx,
        pack,
        f,
        line,
        f"`{name}` does not exist in version 1",
        f"The repository declares {pack.library} 1, which has no `{name}`.",
        "Use the version 1 API, or raise the declared version.",
    )


def declared_major(ctx: Context, library: str) -> int:
    """The major version the repository's dependency files pin a library to (``>=2``, ``==1.10``, ``<2``); 0 when
    none says."""
    pin = re.compile(r"(?<![\w-])" + re.escape(library) + _PIN, re.IGNORECASE)
    for path in _DEP_FILES:
        m = pin.search("\n".join(ctx.head.lines(path)))
        if m:
            return int(m.group(2)) - (1 if m.group(1) == "<" else 0)
    return 0


# -- session scope ----------------------------------------------------------------------------------------------------


def _session_scope(ctx: Context, pack: RulePack, files: list[_File]) -> list[Finding]:
    """A session opened on an added line, outside a ``with`` block, and never closed, returned or yielded by the
    function that opened it."""
    return [
        _finding(
            ctx,
            pack,
            f,
            line,
            f"session `{var}` is never closed",
            "The session holds a connection until it is closed; this function neither closes nor returns it.",
            "Open it with `with`, or close it in finally.",
        )
        for f in files
        for fn in _functions(f.tree)
        for var, line in _opened_sessions(fn, f, _session_factories(f, pack.marker), pack)
        if not _released(fn, var, pack.methods)
    ]


def _session_factories(f: _File, marker: str) -> set[str]:
    """Module-level names bound to a session factory (``SessionLocal = sessionmaker(...)``)."""
    return {
        t.id
        for a in f.tree.body
        if isinstance(a, ast.Assign) and isinstance(a.value, ast.Call) and f.name_of(a.value) == marker
        for t in a.targets
        if isinstance(t, ast.Name)
    }


def _opened_sessions(fn: _Function, f: _File, factories: set[str], pack: RulePack) -> Iterator[tuple[str, int]]:
    """(name, line) of each ``s = Session(...)`` / ``s = factory()`` on an added line."""
    for a in ast.walk(fn):
        if not isinstance(a, ast.Assign) or len(a.targets) != 1 or a.lineno not in f.added:
            continue
        target, value = a.targets[0], a.value
        if isinstance(target, ast.Name) and isinstance(value, ast.Call) and _opens_session(f, value, factories, pack):
            yield target.id, a.lineno


def _opens_session(f: _File, call: ast.Call, factories: set[str], pack: RulePack) -> bool:
    return f.name_of(call) in pack.names or dotted(call.func) in factories


def _released(fn: _Function, var: str, close: frozenset[str]) -> bool:
    """Whether the function closes the session, hands it on (return / yield it), or uses it as a context manager."""
    return any(_closes(n, var, close) or _hands_on(n, var) or _manages(n, var) for n in ast.walk(fn))


def _closes(n: ast.AST, var: str, close: frozenset[str]) -> bool:
    return isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in close and dotted(n.func.value) == var


def _hands_on(n: ast.AST, var: str) -> bool:
    """``return s`` / ``yield s`` / ``return s, x``: the caller gets the session itself."""
    value = n.value if isinstance(n, ast.Return | ast.Yield) else None
    items = value.elts if isinstance(value, ast.Tuple) else [value]
    return any(isinstance(x, ast.Name) and x.id == var for x in items)


def _manages(n: ast.AST, var: str) -> bool:
    return isinstance(n, ast.With | ast.AsyncWith) and any(dotted(i.context_expr) == var for i in n.items)


_CHECKS: dict[str, Callable[[Context, RulePack, list[_File]], list[Finding]]] = {
    "workflow-determinism": _workflow_determinism,
    "lifespan-events": _lifespan_events,
    "yield-dependency-cleanup": _yield_dependency_cleanup,
    "enqueue-in-transaction": _enqueue_in_transaction,
    "pydantic-major": _pydantic_major,
    "session-scope": _session_scope,
}
