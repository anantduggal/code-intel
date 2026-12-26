"""Package contracts: what an installed package's function promises, for each call a change adds to it.

A change that calls a function of an installed package (``requests.get``, ``json.loads`` of a vendored library, a
framework's helper) relies on that function's contract: the arguments it takes, what it says it does, what it raises
and on which input, whether it can return None. None of that is in the repository, so a reviewer who sees only the
diff and the repository's own code cannot check the call against it.

For each call on a line the change added, the callee is named through the file's own imports
(:func:`code_intel.review.contracts.file_imports`), then found in the repository's own site-packages: the longest
module prefix that is a ``.py`` file or a package there, then the function or class (or a class's method), following a
package's re-exports (``from .api import get``, ``from .fields import *``) a few steps. Its source is parsed with
``ast``, never imported or run. The contract shown is the function's signature, the first lines of its docstring, the
lines that raise or assert (each with the ``if`` that guards it), and what :func:`code_intel.review.contracts.
contract_of` reads from its body's structure: a None it can return, a deprecation. A class called is
shown by its ``__init__``.

Where site-packages is: the directories given (``--site-packages``, or ``CODE_INTEL_SITE_PACKAGES`` separated by the
path separator), else the repository's own virtualenv (``.venv``, ``venv`` or ``env`` in its root). With none there is
no contract to show, and the field says so by being None. A name whose top module is one of the repository's own is
left out: the repository's functions have their own contracts (:mod:`code_intel.review.contracts`). Paths are shown
relative to site-packages, so no local path reaches a prompt. Everything is capped: functions per text and tokens.
"""

from __future__ import annotations

import ast
import os
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from code_intel.advanced.budget import estimate_tokens
from code_intel.constants import NodeKind
from code_intel.models import Node
from code_intel.review.checks import Context, is_test_path
from code_intel.review.contracts import contract_of, dotted, resolve
from code_intel.review.model import Report
from code_intel.review.python_sites import absolute_imports
from code_intel.review.snapshot import NamedFiles, tracked_at
from code_intel.review.sources import as_lines
from pipeline.source import parse_python

SITE_ENV = "CODE_INTEL_SITE_PACKAGES"
VENVS = (".venv", "venv", "env")
MAX_FUNCTIONS = 8  # contracts in one text
UNIT_TOKENS = 600  # the budget of one unit's contracts
CHANGE_TOKENS = 1_500  # the budget of a whole change's contracts (the review's context section)
MAX_DOC_LINES = 2
MAX_GUARDS = 4  # raise and assert lines per function
MAX_HOPS = 3  # re-exports followed to find a name
MAX_BYTES = 2_000_000  # a larger source file is not parsed
_LINE_CHARS = 200
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def site_dirs(repo: Path | None, given: Sequence[Path | str] = ()) -> list[Path]:
    """The site-packages directories to read: *given*, else ``CODE_INTEL_SITE_PACKAGES``, else the virtualenv in
    *repo*'s root. Only existing directories."""
    dirs = [Path(p) for p in given] or [Path(p) for p in os.environ.get(SITE_ENV, "").split(os.pathsep) if p]
    if not dirs and repo is not None:
        dirs = sorted(d for v in VENVS for d in (repo / v / "lib").glob("python3*/site-packages"))
    return [d for d in dirs if d.is_dir()]


def why_none(given: Sequence[Path | str] = ()) -> str:
    """Why no site-packages directory was found, for a review's stats: the contracts are then left out."""
    if given:
        return "no --site-packages directory exists"
    if os.environ.get(SITE_ENV):
        return f"no {SITE_ENV} directory exists"
    return "no site-packages found: no --site-packages, no CODE_INTEL_SITE_PACKAGES, no .venv, venv or env in the repository"


def for_review(report: Report, repo: Path | None = None, given: Sequence[Path | str] = ()) -> Packages | None:
    """The installed packages of *report*'s repository (*repo*, else the one its graph was read from); None when no
    site-packages directory is found, so the contracts stay unshown (None) rather than empty."""
    ctx = report.context
    root = repo if repo is not None else (ctx.head.repo if ctx is not None else None)
    dirs = site_dirs(root, given)
    if not dirs:
        return None
    paths = ctx.head.files if ctx is not None else tracked_at(root, report.head_sha) if root is not None else []
    return Packages(dirs, top_modules(paths))


def change_text(ctx: Context, packages: Packages, tokens: int = CHANGE_TOKENS) -> str:
    """The contracts of the installed package functions every added line of the change calls (test files left out),
    within *tokens*: the review's context section."""
    calls: dict[str, str] = {}  # name -> where the change first calls it
    for fd in ctx.diff.files:
        path = fd.new_path
        if not path or not ctx.head.is_python(path) or is_test_path(path):
            continue
        added = {n for h in fd.hunks for n in h.added}
        for name, line in called(ctx.head.lines(path), added, packages.local):
            calls.setdefault(name, f"{path}:{line}")
    return packages.text(calls.items(), tokens=tokens)


def top_modules(paths: Iterable[str]) -> frozenset[str]:
    """The repository's own top-level module names: each Python file's first folder or file (``src/`` looked through)."""
    out: set[str] = set()
    for p in paths:
        if not p.endswith(".py"):
            continue
        parts = p.split("/")
        parts = parts[1:] if parts[0] == "src" and len(parts) > 1 else parts
        out.add(parts[0].removesuffix(".py"))
    return frozenset(out)


def called(lines: list[str], added: Iterable[int], local: frozenset[str] = frozenset()) -> list[tuple[str, int]]:
    """The dotted names the *added* lines of a file call, through its absolute imports, each once with the line of its
    first call, in line order; one whose top module is the repository's own (*local*) is left out."""
    try:
        tree = parse_python("\n".join(lines))
    except (SyntaxError, ValueError):
        return []
    imports, wanted = absolute_imports(ast.walk(tree)), set(added)
    found = sorted(
        (node.lineno, node.col_offset, name)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and node.lineno in wanted and (name := resolve(imports, dotted(node.func)))
    )
    out: dict[str, int] = {}
    for line, _col, name in found:
        if name.split(".")[0] not in local:
            out.setdefault(name, line)
    return list(out.items())


@dataclass(frozen=True)
class PackageContract:
    """One installed function's contract, as a prompt shows it."""

    name: str  # as the change calls it, through its imports: ``requests.get``
    where: str  # file and line, relative to its site-packages: ``requests/api.py:62``
    signature: str
    doc: tuple[str, ...] = ()
    guards: tuple[tuple[int, str], ...] = ()  # (line, raise or assert), each raise with the condition that guards it
    facts: tuple[str, ...] = ()  # from its body: "returns at N: None ...", "deprecated: ..."

    def text(self, called_at: str = "") -> str:
        """The block a prompt shows, in the shape of the repository's own callee contracts: a header naming where the
        change calls it, then its ``def``, ``doc:``, ``raises at N:`` and ``returns at N:`` lines."""
        rows = [f"{self.name} ({self.where})" + (f", called at {called_at}" if called_at else "") + ":", f"    {self.signature}"]
        rows += [f"    doc: {d}" for d in self.doc] + [f"    raises at {n}: {g}" for n, g in self.guards]
        return "\n".join(rows + [f"    {f}" for f in self.facts])


@dataclass(frozen=True)
class _Found:
    site: Path
    path: Path
    lines: list[str]
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


class Packages:
    """The installed packages of one repository, read from its site-packages: each file parsed once."""

    def __init__(self, dirs: Sequence[Path], local: frozenset[str] = frozenset()) -> None:
        self.dirs = list(dirs)
        self.local = local  # the repository's own top modules: never read from site-packages
        self._parsed: dict[Path, tuple[list[str], ast.Module] | None] = {}
        self._files = NamedFiles(ignored=True)  # packages can lie in the project, tracked, and a .venv is one that git ignores
        self._contracts: dict[str, PackageContract | None] = {}

    def text(self, calls: Iterable[tuple[str, str]], *, tokens: int = UNIT_TOKENS, most: int = MAX_FUNCTIONS) -> str:
        """The contracts of the *calls* (a dotted name and where the change calls it) that are installed functions, one
        block each, within *most* blocks and *tokens*; "(N more)" counts the ones left out. "" when none is found."""
        blocks: list[str] = []
        more = 0
        for name, at in calls:
            found = self.contract(name)
            if found is None:
                continue
            block = found.text(at)
            if len(blocks) < most and estimate_tokens("\n".join([*blocks, block])) <= tokens:
                blocks.append(block)
            else:
                more += 1
        return "\n".join(blocks + ([f"({more} more)"] if more else []))

    def contract(self, name: str) -> PackageContract | None:
        """The contract of the installed function or class *name* (dotted, as called); None when it is not found."""
        if name not in self._contracts:
            local = name.split(".")[0] in self.local
            found = None if local else self._locate(name.split("."), MAX_HOPS)
            self._contracts[name] = _contract(name, found) if found is not None else None
        return self._contracts[name]

    def _locate(self, parts: list[str], hops: int) -> _Found | None:
        """The def or class *parts* names: the longest module prefix found in site-packages, then the name in it."""
        for cut in range(len(parts) - 1, 0, -1):
            module, attrs = parts[:cut], parts[cut:]
            hit = self._module_file(module)
            if hit is not None:
                return self._in_module(module, hit, attrs, hops)
        return None

    def _module_file(self, module: list[str]) -> tuple[Path, Path] | None:
        for site in self.dirs:
            base = site.joinpath(*module)
            for path in (base.with_name(base.name + ".py"), base / "__init__.py"):
                if path.is_file():
                    return site, path
        return None

    def _in_module(self, module: list[str], hit: tuple[Path, Path], attrs: list[str], hops: int) -> _Found | None:
        site, path = hit
        parsed = self._parse(path)
        if parsed is None:
            return None
        lines, tree = parsed
        node = _member(_top(tree.body, attrs[0]), attrs[1:])
        if node is not None:
            return _Found(site, path, lines, node)
        if hops <= 0:
            return None
        package = module if path.name == "__init__.py" else module[:-1]
        for source in _sources(tree, package, attrs[0]):
            found = self._locate([*source, *attrs[1:]], hops - 1)
            if found is not None:
                return found
        return None

    def _parse(self, path: Path) -> tuple[list[str], ast.Module] | None:
        if path not in self._parsed:
            self._parsed[path] = _read(path, self._files)
        return self._parsed[path]


def _read(path: Path, files: NamedFiles) -> tuple[list[str], ast.Module] | None:
    try:
        if path.stat().st_size > MAX_BYTES:
            return None
        text = (files.read(path) or b"").decode(errors="replace")
        return as_lines(text), parse_python(text)
    except (OSError, SyntaxError, ValueError):
        return None


def _top(body: list[ast.stmt], name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | None:
    """The module's last top-level def or class named *name* (a later def of a name replaces an earlier one)."""
    return next((n for n in reversed(body) if isinstance(n, _DEFS) and n.name == name), None)


def _member(node: ast.AST | None, rest: list[str]) -> ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | None:
    """*node* itself, or the method *rest* names in it when it is a class (one level)."""
    if node is None or not rest:
        return node if isinstance(node, _DEFS) else None
    if isinstance(node, ast.ClassDef) and len(rest) == 1:
        return _top(node.body, rest[0])
    return None


def _sources(tree: ast.Module, package: list[str], name: str) -> list[list[str]]:
    """Where a module takes *name* from: ``from .x import name`` (or ``... as name``) and ``from x import *``, as
    dotted parts, relative imports resolved against *package*."""
    out: list[list[str]] = []
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom):
            continue
        base = (
            [*package[: len(package) - node.level + 1], *(node.module or "").split(".")] if node.level else (node.module or "").split(".")
        )
        base = [p for p in base if p]
        out += [[*base, a.name] for a in node.names if (a.asname or a.name) == name or a.name == "*"]
    return [[*src[:-1], name] if src[-1] == "*" else src for src in out]


def _contract(name: str, found: _Found) -> PackageContract:
    """The contract shown for a found def (a class: its ``__init__`` and the class's docstring)."""
    node = found.node
    fn = _top(node.body, "__init__") if isinstance(node, ast.ClassDef) else node
    sig = _signature(fn) if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) else ""
    signature = f"class {node.name}" + (f": {sig}" if sig else "") if isinstance(node, ast.ClassDef) else sig
    doc = [t.strip() for t in (ast.get_docstring(node) or "").splitlines() if t.strip()][:MAX_DOC_LINES]
    guards, facts = ([], []) if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) else (_guards(fn), _facts(found, fn))
    where = f"{found.path.relative_to(found.site).as_posix()}:{node.lineno}"
    return PackageContract(name, where, signature[:_LINE_CHARS], tuple(d[:_LINE_CHARS] for d in doc), tuple(guards), tuple(facts))


def _signature(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    head = f"{'async ' if isinstance(fn, ast.AsyncFunctionDef) else ''}def {fn.name}({ast.unparse(fn.args)})"
    return head + (f" -> {ast.unparse(fn.returns)}" if fn.returns is not None else "")


def _guards(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[tuple[int, str]]:
    """The function's own raise and assert lines in line order, each raise with the ``if`` test that guards it (an
    ``else`` branch's as ``not (...)``), each line cut short; nested defs are not the function's."""
    found: list[tuple[int, str]] = []
    stack: list[tuple[ast.AST, str]] = [(s, "") for s in fn.body]
    while stack:
        node, cond = stack.pop()
        if isinstance(node, (*_DEFS, ast.Lambda)):
            continue
        if isinstance(node, ast.Raise | ast.Assert):
            text = ast.unparse(node)
            found.append((node.lineno, f"if {cond}: {text}" if cond and isinstance(node, ast.Raise) else text))
        if isinstance(node, ast.If):
            test = ast.unparse(node.test)
            stack += [(s, test) for s in node.body] + [(s, f"not ({test})") for s in node.orelse]
        else:
            stack += [(c, cond) for c in ast.iter_child_nodes(node)]
    return [(line, text[:_LINE_CHARS]) for line, text in sorted(found)][:MAX_GUARDS]


def _facts(found: _Found, fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    """What :func:`contract_of` reads from the body's own structure: a None it can return and a deprecation. Not what
    it raises (the guards show that, with their conditions), and not its needs, side effects or weak spots: those are
    read by names tuned to an application's own code (a ``file.flush()`` reads as a database session's), which a
    library's code would turn into wrong claims."""
    node = Node(
        id=f"{found.path.name}:{fn.name}",
        name=fn.name,
        kind=NodeKind.FUNCTION,
        file_path=found.path.as_posix(),
        start_line=fn.lineno,
        end_line=fn.end_lineno or fn.lineno,
    )
    got = contract_of(found.lines, node)
    returns = f"returns at {got.none_line}: None (a value elsewhere)" if got.none_line else f"returns: {got.returns_none}"
    return ([returns] if got.returns_none else []) + ([f"deprecated: {got.deprecated}"] if got.deprecated else [])
