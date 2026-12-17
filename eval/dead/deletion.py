"""The deletion oracle: is a flagged symbol really dead? Delete it in a temp copy and see what breaks.

Per symbol, in a git worktree of the fixture at its pinned sha (restored after each symbol):
  1. delete the symbol's lines (decorators through the end; an emptied block gets ``pass``);
  2. byte-compile the file;
  3. pyflakes the file: a NEW "undefined name" for the symbol = a same-module read that no test exercised;
  4. import every module of the package (fresh process) and diff the failures against the pristine tree;
  5. run the test suite (click / rich / flask: all of it, it takes seconds; Django / code-intel: the test
     modules that mention the symbol's name or module, because the full suites take many minutes), and diff the
     failing tests against the pristine run on the same selection;
  6. scan the pristine repo for every other occurrence of the name (``git grep -w``) and classify each one with
     the stdlib ``ast`` / ``tokenize``: an import of it, an attribute read (resolved with Jedi, allowed as
     secondary evidence), a string (getattr / registry / ``__all__``), config, docs, a comment.

Verdicts (the first that applies):
    alive          a check failed, or a static use exists (import, Jedi-resolved attribute read, dispatch to an
                   override of a method an in-repo base defines, an entry point in packaging config)
    test_only      the only failures are in tests and every static use is in test code (deleting breaks tests:
                   NOT dead; its own category)
    unused_export  a library's public API (eval/labels/README.md definition) with no in-repo use: NOT dead
    unsure         nothing failed, but the name appears as a string, in config, as an attribute read Jedi cannot
                   resolve, in a doctest, or as an override of an external base's method
    dead           nothing failed and nothing else names it

Why grep and Jedi on top of the dynamic checks: tests cover only part of a repo, so "the tests pass" alone would
call an untested-but-called helper dead. The static scan closes that hole without using code-intel's graph
(never grade the tool with its own graph). Why "unsure" is its own verdict, not "alive": a name in a string is
evidence of possible dynamic use, not proof; the precision headline counts unsure as NOT dead (strict), and the
lenient figure that leaves unsure out is printed beside it.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
import random
import re
import subprocess
import sys
import time
import tokenize
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path

from eval.dead.fixtures import FIXTURES, WORK, Fixture, background, git_env
from eval.dead.symbols import Index, Symbol, inventory

IMPORT_ALL = Path(__file__).resolve().parent / "_import_all.py"
IO_PROTOCOL = frozenset(
    {
        "read",
        "read1",
        "readall",
        "readinto",
        "readinto1",
        "readline",
        "readlines",
        "write",
        "writelines",
        "readable",
        "writable",
        "seekable",
        "seek",
        "tell",
        "truncate",
        "flush",
        "close",
        "fileno",
        "isatty",
        "detach",
        "closed",
        "buffer",
        "encoding",
        "errors",
        "newlines",
        "mode",
        "name",
    }
)
# Modules a framework reads by NAME, never through an import in the repo: Sphinx's docs/conf.py, Django settings,
# pytest's conftest.py, nox/fabric task files, setup.py. A module-level name there is consumed by the framework
# (first seen: click docs/conf.py::autodoc_preserve_defaults graded dead by the first oracle run, 02:17).
FRAMEWORK_READ_FILE_RE = re.compile(
    r"(^|/)(conf|settings|[\w]*_settings|settings_[\w]+|conftest|noxfile|fabfile|setup|manage|wsgi|asgi|"
    r"gunicorn[\w.]*|celeryconfig|tasks|dodo|pavement)\.py$"
)
# Methods an outside framework finds by NAME on any object (no in-repo reference): IPython / Jupyter display hooks,
# the rich console protocol, pickling and copy hooks, numpy / pandas interop. Calibration (rich, 02:35) found
# `_repr_mimebundle_` human-alive and oracle-dead before this rule.
DUCK_PROTOCOL_RE = re.compile(
    r"^(_repr_\w+_|_ipython_\w+|_rich_\w*|__rich\w*__|_repr_html_|__getstate__|__setstate__|"
    r"__reduce\w*__|__array\w*__|__dataframe__|__fspath__|__json__|__html__|__pt_repr__)$"
)
# module-level names pytest looks up itself (markers, plugins, collection control); deleting one changes which tests
# run or how, which a test run on another platform cannot see (rich's Windows-only pytestmark)
PYTEST_MAGIC_NAMES = frozenset({"pytestmark", "pytest_plugins", "collect_ignore", "collect_ignore_glob"})
IGNORED_PATH_RE = re.compile(r"^\.(github|gitlab|circleci|azure-pipelines)/|^\.pre-commit-config|^\.readthedocs")
CHANGELOG_RE = re.compile(r"(^|/)(CHANGES|CHANGELOG|HISTORY|NEWS|RELEASE)[^/]*$", re.IGNORECASE)
DOC_SUFFIXES = (".rst", ".md", ".txt", ".html")
CONFIG_SUFFIXES = (".toml", ".cfg", ".ini", ".yaml", ".yml", ".json", ".jinja", ".j2", ".tmpl", ".tpl")
TEST_PATH_RE = re.compile(r"(^|/)(tests?|testing)(/|$)|(^|/)test_[^/]*\.py$|_test\.py$|(^|/)conftest\.py$")
ATTR_CAP = 40  # more attribute reads than this → "unsure: common name" (Jedi on each costs ~0.3 s)
SEED = 20261216
# Decorators that only wrap or describe a function. Any OTHER decorator may register it somewhere (a CLI command,
# a route, a signal, a registry dict), and deleting a registered function changes behaviour even when no test
# notices: so the oracle calls it alive (registration vocabulary) or unsure (an unknown decorator).
TRANSPARENT_DECORATORS = re.compile(
    r"^@?(staticmethod|classmethod|property|abstractmethod|abc\.abstract\w*|\w+\.(setter|getter|deleter)|"
    r"(functools\.)?(wraps\(.*\)|lru_cache.*|cache|cached_property|total_ordering|singledispatch\w*)|"
    r"(contextlib\.)?(async)?contextmanager|(typing\.|t\.|typing_extensions\.)?(overload|final|override|no_type_check)|"
    r"(dataclasses\.)?dataclass(\(.*\))?|(t\.)?runtime_checkable|deprecated.*|pytest\.mark\..*|"
    r"(unittest\.)?(skip\w*|expectedFailure).*|mock\.patch.*|patch.*)$",
    re.DOTALL,
)
REGISTRATION_WORDS = re.compile(
    r"\b(command|group|route|register\w*|connect|receiver|fixture|hook\w*|task|callback|result_callback|handler|"
    r"listen\w*|subscribe\w*|on_\w+|signal|plugin|implementation|impl|add_\w+|get|post|put|delete|patch|"
    r"websocket|before_request|after_request|teardown_\w+|errorhandler|template_\w+|context_processor|"
    r"app_\w+|filter|simple_tag|inclusion_tag|admin\.register|display|action)\b"
)


@dataclass
class Verdict:
    key: str
    kind: str
    verdict: str  # dead | alive | test_only | unused_export | unsure | error
    reason: str
    evidence: list[str] = field(default_factory=list)
    checks: dict = field(default_factory=dict)
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return asdict(self)


def is_test_path(path: str) -> bool:
    return bool(TEST_PATH_RE.search(path))


def is_public_api(fx: Fixture, sym: Symbol) -> bool:
    """Library public API, as eval/labels/README.md defines it (the labellers' rule, reused so grades agree)."""
    if fx.kind != "library" or is_test_path(sym.file) or sym.kind in ("nested", "import", "variable"):
        return False
    pkg = next((p for p in fx.packages if sym.file.startswith(p + "/")), None)
    if pkg is None:
        return False
    rel_parts = sym.file[len(pkg) + 1 :].split("/")
    if any(p.startswith("_") for p in rel_parts[:-1]):
        return False
    stem = rel_parts[-1][:-3]
    if stem.startswith("_") and stem not in ("__init__", "__main__"):
        return False
    return not any(p.startswith("_") for p in sym.qualname.split("."))


# ---------------------------------------------------------------- the static scan of other occurrences


class _FileFacts:
    """Where a name occurs in one Python file, by role. Built once per (file, name)."""

    def __init__(self, text: str, name: str) -> None:
        self.roles: dict[int, set[str]] = {}
        # (line, col of the attribute name, top-level module the base name was imported as, or None) for Jedi
        self.attr_cols: list[tuple[int, int, str | None]] = []
        self.doctest = ">>>" in text
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            self.unparsable = True
            return
        self.unparsable = False
        lines = text.splitlines()
        docstring_nodes: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                body = getattr(node, "body", [])
                if (
                    body
                    and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)
                ):
                    docstring_nodes.add(id(body[0].value))
        word = re.compile(rf"\b{re.escape(name)}\b")
        module_alias = {  # `import setuptools` / `import os.path as osp`: the name is a module, not a repo object
            a.asname or a.name.split(".")[0]: a.name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for a in node.names
        }
        for node in ast.walk(tree):
            ln = getattr(node, "lineno", None)
            if ln is None:
                continue
            role = None
            if isinstance(node, ast.Name) and node.id == name:
                role = "name_load" if isinstance(node.ctx, ast.Load) else "name_store"
            elif isinstance(node, ast.Attribute) and node.attr == name:
                role = "attr_load" if isinstance(node.ctx, ast.Load) else "attr_store"
                if role == "attr_load":
                    end_ln, end_col = node.end_lineno or ln, node.end_col_offset or 0
                    base = module_alias.get(node.value.id) if isinstance(node.value, ast.Name) else None
                    self.attr_cols.append((end_ln, max(end_col - len(name), 0), base))
            elif isinstance(node, ast.ImportFrom) and any(a.name == name for a in node.names):
                role = "import"
            elif isinstance(node, ast.Import) and any(a.name.split(".")[-1] == name for a in node.names):
                role = "import"
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
                role = "other_def"
            elif isinstance(node, ast.arg) and node.arg == name:
                role = "param"
            elif isinstance(node, ast.keyword) and node.arg == name:
                role = "keyword"
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and word.search(node.value):
                role = "docstring" if id(node) in docstring_nodes else "string"
                if role == "docstring" and ">>>" in node.value:
                    role = "doctest"
            if role:
                self.roles.setdefault(ln, set()).add(role)
        # comments: tokenize, because ast drops them
        try:
            for tok in tokenize.generate_tokens(io.StringIO(text).readline):
                if tok.type == tokenize.COMMENT and word.search(tok.string):
                    self.roles.setdefault(tok.start[0], set()).add("comment")
        except (tokenize.TokenError, IndentationError, SyntaxError):
            pass
        self.lines = lines

    def star_imports(self, text: str) -> list[str]:
        return re.findall(r"^\s*from\s+([\w.]+)\s+import\s+\*", text, re.MULTILINE)


class Scanner:
    """Classifies every occurrence of a symbol's name in the PRISTINE checkout."""

    def __init__(self, fx: Fixture, checkout: Path) -> None:
        self.fx = fx
        self.root = checkout
        self._jedi_project = None
        # top-level importable names of the repo (packages and their parents): a module read on anything else is external
        self._repo_tops = {Path(p).parts[-1] for p in fx.packages} | {Path(p).parts[0] for p in fx.packages}

    def _grep(self, name: str) -> dict[str, list[int]]:
        proc = subprocess.run(
            ["git", "grep", "-n", "-w", "-I", "-F", "-e", name],
            cwd=self.root,
            capture_output=True,
            text=True,
            errors="replace",
            env=git_env(),
        )
        hits: dict[str, list[int]] = {}
        # split on "\n" only: str.splitlines() also breaks on \x0b, \x1c and \u2028, which rich's test data
        # contains, and the pieces are not "path:line:text" records (Text.on, Bar and Color errored that way)
        for line in proc.stdout.split("\n"):
            parts = line.split(":", 2)
            if len(parts) == 3 and parts[1].isdigit():
                hits.setdefault(parts[0], []).append(int(parts[1]))
        return hits

    @lru_cache(maxsize=4096)  # noqa: B019 - one Scanner per run
    def _text(self, path: str) -> str:
        try:
            return (self.root / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def _jedi(self):
        if self._jedi_project is None:
            import jedi

            jedi.settings.cache_directory = str(WORK / "jedi-cache")
            paths = [str(self.root / p) for p in self.fx.pythonpath]
            self._jedi_project = jedi.Project(str(self.root), added_sys_path=paths, smart_sys_path=False)
        return self._jedi_project

    def jedi_targets(self, path: str, line: int, col: int) -> list[tuple[str, int, str]] | None:
        """[(repo-relative file, line, name)] Jedi resolves the attribute at (line, col) to; None = unresolved."""
        import jedi

        try:
            script = jedi.Script(self._text(path), path=str(self.root / path), project=self._jedi())
            names = script.goto(line, col, follow_imports=True) or script.infer(line, col)
        except Exception:  # noqa: BLE001 - jedi raises many internal errors on odd code
            return None
        out = []
        for n in names:
            mp = n.module_path
            if mp is None or n.line is None:
                out.append(("<builtin>", 0, n.name))
                continue
            try:
                rel = str(Path(mp).resolve().relative_to(self.root.resolve()))
            except ValueError:
                rel = "<external>"
            out.append((rel, n.line, n.name))
        return out or None

    def classify(self, sym: Symbol, index: Index) -> dict:
        """{"refs": {role: [path:line]}, "alive": [...], "unsure": [...], "test_refs_only": bool}."""
        name = sym.name
        refs: dict[str, list[str]] = {}
        alive: list[str] = []
        unsure: list[str] = []
        attr_sites: list[tuple[str, int, int]] = []
        nontest_use = False
        for path, lines in sorted(self._grep(name).items()):
            if CHANGELOG_RE.search(path) or IGNORED_PATH_RE.search(path):
                continue  # changelogs mention removed names; CI config never names a Python symbol
            outside = [ln for ln in lines if not (path == sym.file and sym.start <= ln <= sym.end)]
            if not outside:
                continue
            if path.endswith(".py"):
                facts = _file_facts(self._text(path), name)
                for ln in outside:
                    for role in sorted(facts.roles.get(ln, {"unparsed"})):
                        refs.setdefault(role, []).append(f"{path}:{ln}")
                        test = is_test_path(path)
                        if role == "import":
                            alive.append(f"imported at {path}:{ln}")
                            nontest_use |= not test
                        elif role == "name_load" and path != sym.file:
                            text = self._text(path)
                            if any(_module_matches(m, sym.file, path) for m in facts.star_imports(text)):
                                alive.append(f"read via star import at {path}:{ln}")
                                nontest_use |= not test
                        elif role == "name_load":
                            nontest_use |= not test  # same file: pyflakes decides after the deletion
                        elif role in ("string", "doctest", "unparsed"):
                            unsure.append(f"{role} at {path}:{ln}")
                            nontest_use |= not test
                # `setuptools.setup(...)` cannot name a repo symbol: reads on a module from outside the repo are skipped
                # (rich's setup.py made SegmentSuite.setup "unsure")
                attr_sites.extend(
                    (path, ln, col)
                    for ln, col, base in facts.attr_cols
                    if not (path == sym.file and sym.start <= ln <= sym.end) and (base is None or base in self._repo_tops)
                )
            elif path.endswith(CONFIG_SUFFIXES) or path in ("setup.py", "setup.cfg", "pyproject.toml"):
                # a word hit in a data file is a name reference only as a value or key, not inside prose or as a
                # fragment (calibration: rich's asv results JSON matched `on` 40 times by accident)
                cfg_lines = self._text(path).splitlines()
                outside = [ln for ln in outside if ln <= len(cfg_lines) and _config_mentions(cfg_lines[ln - 1], name)]
                if not outside:
                    continue
                for ln in outside:
                    refs.setdefault("config", []).append(f"{path}:{ln}")
                if Path(path).name in ("setup.py", "setup.cfg", "pyproject.toml"):
                    alive.append(f"named in packaging config {path}:{outside[0]}")
                else:
                    unsure.append(f"config at {path}:{outside[0]}")
                nontest_use = True
            elif path.endswith(DOC_SUFFIXES):
                for ln in outside:
                    refs.setdefault("docs", []).append(f"{path}:{ln}")
            else:
                for ln in outside:
                    refs.setdefault("other_file", []).append(f"{path}:{ln}")
                unsure.append(f"other file {path}:{outside[0]}")
                nontest_use = True

        # attribute reads: resolve with Jedi (secondary evidence) when few enough
        if attr_sites:
            if len(attr_sites) > ATTR_CAP:
                unsure.append(f"common name: {len(attr_sites)} attribute reads (> {ATTR_CAP}, not resolved)")
                nontest_use |= any(not is_test_path(p) for p, _, _ in attr_sites)
            else:
                family = _class_family(sym, index)
                for path, ln, col in attr_sites:
                    targets = self.jedi_targets(path, ln, col)
                    where = f"{path}:{ln}"
                    if targets is None:
                        unsure.append(f"unresolved attribute read at {where}")
                        nontest_use |= not is_test_path(path)
                        continue
                    hit = None
                    for tf, tl, _tn in targets:
                        if tf == sym.file and sym.start <= tl <= sym.end:
                            hit = f"attribute read resolved to it (Jedi) at {where}"
                        elif family and (tf, tl) in family:
                            hit = f"dispatch: attribute read at {where} resolves to {tf}:{tl}, a same-named method in its class family"
                        if hit:
                            break
                    if hit:
                        alive.append(hit)
                        nontest_use |= not is_test_path(path)
        return {"refs": refs, "alive": alive, "unsure": unsure, "nontest_use": nontest_use}


def _config_mentions(line: str, name: str) -> bool:
    n = re.escape(name)
    return bool(
        re.search(rf"""["'](?:[\w./-]*[.:/])?{n}(?:[.:][\w.:]*)?["']""", line)  # "name", "pkg.mod:name", "pkg.Cls.m"
        or re.search(rf"[:=]\s*(?:[\w.]*[.:])?{n}\s*(?:#.*)?$", line)  # key = pkg.mod:name / key: name
        or re.search(rf"^\s*[\"']?{n}[\"']?\s*[:=]", line)
    )  # name = ... / name: ...


@lru_cache(maxsize=8192)
def _file_facts(text: str, name: str) -> _FileFacts:
    return _FileFacts(text, name)


def _module_matches(module: str, sym_file: str, importer: str) -> bool:
    if module.startswith("."):
        return True  # relative star import: assume it may be ours (conservative → alive)
    dotted = sym_file[:-3].replace("/", ".").removesuffix(".__init__")
    return dotted.endswith(module) or module.endswith(dotted.split(".", 1)[-1])


def _class_family(sym: Symbol, index: Index) -> set[tuple[str, int]]:
    """(file, line) of same-named methods on the symbol's in-repo ancestors and descendants (by base-class name)."""
    if sym.kind != "method" or not sym.parent_class:
        return set()
    classes = [s for s in index.by_key.values() if s.kind == "class"]
    by_name: dict[str, list[Symbol]] = {}
    for c in classes:
        by_name.setdefault(c.name, []).append(c)

    def base_names(c: Symbol) -> list[str]:
        return [b.split("[", 1)[0].rsplit(".", 1)[-1].strip() for b in c.bases]

    own = index.get(sym.file, sym.parent_class)
    if own is None:
        return set()
    family: set[str] = set()
    todo = [own]
    while todo:  # ancestors
        c = todo.pop()
        for b in base_names(c):
            for bc in by_name.get(b, []):
                if bc.key not in family:
                    family.add(bc.key)
                    todo.append(bc)
    changed = True
    desc = {own.key}
    while changed:  # descendants
        changed = False
        for c in classes:
            if c.key not in desc and any(bc.key in desc for b in base_names(c) for bc in by_name.get(b, [])):
                desc.add(c.key)
                changed = True
    family |= desc - {own.key}
    out = set()
    for key in family:
        file, qual = key.split("::", 1)
        m = index.get(file, f"{qual}.{sym.name}")
        if m is not None:
            out.add((m.file, m.line))
            out.add((m.file, m.start))
    return out


def _external_override(sym: Symbol, index: Index) -> str | None:
    """'Base' when the method's class (or an in-repo ancestor) has a base not defined in the repo, else None."""
    if sym.kind != "method" or not sym.parent_class:
        return None
    names = {s.name for s in index.by_key.values() if s.kind == "class"}
    top_packages = {s.file.split("/", 1)[0] for s in index.by_key.values()} | {
        p.rsplit("/", 1)[-1] for s in index.by_key.values() for p in [s.file.rsplit("/", 1)[0]]
    }
    own = index.get(sym.file, sym.parent_class)
    seen, todo = set(), [own] if own else []
    while todo:
        c = todo.pop()
        if c.key in seen:
            continue
        seen.add(c.key)
        for b in c.bases:
            head = b.split("[", 1)[0].strip()
            bare = head.rsplit(".", 1)[-1]
            if bare in ("object", "Generic", "Protocol", "NamedTuple", "TypedDict", "Enum", "IntEnum", "ABC") or "metaclass" in b:
                continue
            # "textwrap.TextWrapper" under a class that is itself named TextWrapper: the dotted head names a
            # module outside the repo, so the base is external (calibration: click _handle_long_word, 02:05)
            external_module = "." in head and head.split(".", 1)[0] not in top_packages
            if bare not in names or bare == c.name or external_module:
                return head
            todo.extend(s for s in index.by_key.values() if s.kind == "class" and s.name == bare)
    return None


# ---------------------------------------------------------------- the dynamic checks


def delete_symbol(path: Path, sym: Symbol) -> None:
    """Remove the symbol's lines; an emptied block gets ``pass`` at the removed statement's indentation."""
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    first = lines[sym.start - 1]
    indent = first[: len(first) - len(first.lstrip())]
    if sym.kind == "import":
        # drop only this name from the import statement; the whole statement if it was the only one
        stmt = "".join(lines[sym.start - 1 : sym.end])
        tree = ast.parse(stmt.strip() if not indent else "if 1:\n" + stmt)
        node = next(n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)))
        keep = [a for a in node.names if (a.asname or a.name.split(".", 1)[0]) != sym.name]
        if keep:
            node.names = keep
            replacement = [indent + ast.unparse(node) + "\n"]
        else:
            replacement = [indent + "pass\n"]
    else:
        replacement = []
    new = lines[: sym.start - 1] + replacement + lines[sym.end :]
    if not replacement and _block_emptied(new, sym.start - 1, indent):
        new.insert(sym.start - 1, indent + "pass\n")
    path.write_text("".join(new), encoding="utf-8")


def _block_emptied(lines: list[str], at: int, indent: str) -> bool:
    """True when nothing at >= ``indent`` follows ``at`` before the block ends (so the header needs a body)."""
    if not indent:
        return False
    for ln in lines[at:]:
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        return len(ln) - len(ln.lstrip()) < len(indent)
    return True


class Workspace:
    """A worktree of the fixture at its sha; every check runs here and the tree is restored after each symbol."""

    def __init__(self, fx: Fixture, name: str = "deletion") -> None:
        self.fx = fx
        self.root = WORK / "copies" / f"{fx.name}-{name}"
        env = git_env()
        if self.root.exists():
            subprocess.run(["git", "worktree", "remove", "--force", str(self.root)], cwd=fx.checkout, env=env, capture_output=True)
        if self.root.exists():
            subprocess.run(["rm", "-rf", str(self.root)], check=True)
        self.root.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "worktree", "add", "--detach", "--force", str(self.root), fx.sha],
            cwd=fx.checkout,
            env=env,
            check=True,
            capture_output=True,
        )
        self.env = dict(env)
        self.env["PYTHONPATH"] = os.pathsep.join(str(self.root / p) for p in fx.pythonpath)
        self.env["PYTHONPYCACHEPREFIX"] = str(WORK / "pycache" / f"{fx.name}-{name}")
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"
        self.env.pop("VIRTUAL_ENV", None)
        for k in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "RAYON_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
            self.env[k] = "2"
        self._test_baseline: dict[tuple[str, ...], set[str]] = {}
        self.import_baseline = self.import_failures()

    def restore(self) -> None:
        subprocess.run(["git", "checkout", "--", "."], cwd=self.root, env=git_env(), check=True)

    def import_failures(self, modules: list[str] | None = None) -> dict[str, str]:
        cmd = background([str(self.fx.python), str(IMPORT_ALL), str(self.root), *self.fx.packages])
        if self.fx.runner == "django":
            cmd.append("--django")
        if modules is not None:
            cmd.append("--modules=" + ",".join(modules))
        proc = subprocess.run(cmd, cwd=self.root, capture_output=True, text=True, env=self.env, timeout=900)
        try:
            return json.loads(proc.stdout.strip().splitlines()[-1])["failed"]
        except (IndexError, ValueError, KeyError):
            return {"<import-all>": (proc.stderr or proc.stdout)[-500:]}

    def affected_modules(self, sym: Symbol) -> list[str]:
        """The deleted symbol's module plus every package module whose text names that module or the symbol.

        Why not import everything: a module that breaks after the deletion is one that imports the name (directly),
        and a transitive importer only fails through it; Django's ~900 modules took ~60 s per symbol under
        background QoS, the affected set a few seconds."""
        stem = Path(sym.file).stem if Path(sym.file).stem != "__init__" else Path(sym.file).parent.name
        proc = subprocess.run(
            ["git", "grep", "-l", "-w", "-I", "-e", stem, "-e", sym.name, "--", *[f"{p}/" for p in self.fx.packages]],
            cwd=self.root,
            capture_output=True,
            text=True,
            errors="replace",
            env=git_env(),
        )
        files = {sym.file} | {f for f in proc.stdout.splitlines() if f.endswith(".py")}
        mods = set()
        for f in files:
            for pkg in self.fx.packages:
                if f.startswith(pkg + "/"):
                    parts = pkg.split("/")
                    parts = parts[1:] if parts[0] in ("src", "lib") and len(parts) > 1 else parts
                    rel = f[len(pkg) + 1 : -3].split("/")
                    if rel[-1] == "__init__":
                        rel = rel[:-1]
                    if rel and rel[-1] == "__main__":
                        continue
                    mods.add(".".join(parts + rel))
        return sorted(mods)

    def test_selection(self, sym: Symbol) -> tuple[str, ...]:
        """Test targets: the whole suite for click / flask (about a second); for the slow suites (rich under
        background QoS: 21-36 s; Django; code-intel), the test files that name the symbol or its module."""
        if self.fx.name in ("click", "flask"):
            return (self.fx.tests,)
        module_stem = Path(sym.file).stem if Path(sym.file).stem != "__init__" else Path(sym.file).parent.name
        pats = [sym.name, module_stem]
        proc = subprocess.run(
            ["git", "grep", "-l", "-w", "-I", *[arg for p in pats for arg in ("-e", p)], "--", f"{self.fx.tests}/"],
            cwd=self.root,
            capture_output=True,
            text=True,
            errors="replace",
            env=git_env(),
        )
        files = sorted(f for f in proc.stdout.split("\n") if f.endswith(".py"))
        # selection runs after the deletion, so the symbol's own file no longer names it: add it back when it is a
        # test file (rich's tests/test_windows_renderer.py::pytestmark was graded by an unrelated file's tests)
        own = [sym.file] if sym.file.startswith(f"{self.fx.tests}/") and Path(sym.file).name.startswith("test_") else []
        files = own + [f for f in files if f not in own]
        if self.fx.runner == "django":
            labels = sorted({f.split("/")[1] for f in files if f.count("/") >= 2})
            return tuple(labels[:6])
        return tuple(f for f in files if Path(f).name.startswith("test_"))[:12]

    def run_tests(self, targets: tuple[str, ...]) -> tuple[set[str], str]:
        if not targets:
            return set(), "no tests selected"
        if self.fx.runner == "django":
            cmd = [str(self.fx.python), "tests/runtests.py", "--parallel", "1", "-v", "1", *targets]
            fail_re = re.compile(r"^(?:FAIL|ERROR): (\S+) \(([^)]+)\)", re.MULTILINE)
        else:
            cmd = [str(self.fx.python), "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rfE", "-x" if False else "--maxfail=50", *targets]
            fail_re = re.compile(r"^(?:FAILED|ERROR) (\S+)", re.MULTILINE)
        proc = subprocess.run(background(cmd), cwd=self.root, capture_output=True, text=True, env=self.env, timeout=1800)
        out = proc.stdout + "\n" + proc.stderr
        fails = {" ".join(m) if isinstance(m, tuple) else m for m in fail_re.findall(out)}
        if proc.returncode not in (0, 1) and not fails:
            # collection error / crash: the whole selection counts as one failure
            fails = {f"<run rc={proc.returncode}>"}
        tail = out.strip().splitlines()[-1] if out.strip() else ""
        return fails, tail

    def test_baseline(self, targets: tuple[str, ...]) -> set[str]:
        if targets not in self._test_baseline:
            self._test_baseline[targets] = self.run_tests(targets)[0]
        return self._test_baseline[targets]


# A run that tested something: pytest's summary counts passed or failed tests; unittest's (Django) says OK or FAILED.
_TESTS_RAN = re.compile(r"\b\d+ (passed|failed)\b|^OK\b|^FAILED \(", re.IGNORECASE)


def ran_no_tests(tail: str) -> bool:
    """Whether a test run's last line shows that no test ran, so "nothing failed" proves nothing: no tests selected,
    every selected file erroring at collection ("9 errors in 1.3s": the baseline run errs the same way, so no failure
    is new), only skips or deselections, unittest's "NO TESTS RAN", or a crash."""
    last = tail.strip().splitlines()[-1] if tail.strip() else ""
    return not _TESTS_RAN.search(last)


def _pyflakes_undefined(path: Path) -> set[str]:
    """Names pyflakes reports undefined in *path* (in-process: pyflakes is pure and scope-aware)."""
    from pyflakes import api, messages

    class _Collect:
        def __init__(self) -> None:
            self.names: set[str] = set()

        def unexpectedError(self, *_a) -> None: ...

        def syntaxError(self, *_a) -> None: ...

        def flake(self, msg) -> None:
            if isinstance(msg, messages.UndefinedName):
                self.names.add(msg.message_args[0])

    rep_ = _Collect()
    # pyflakes calls only flake / syntaxError / unexpectedError, so a duck-typed collector is its reporter
    api.check(path.read_text(encoding="utf-8"), str(path), rep_)  # pyright: ignore[reportArgumentType]
    return rep_.names


def grade(ws: Workspace, scanner: Scanner, sym: Symbol, index: Index, run_tests: bool = True) -> Verdict:
    t0 = time.monotonic()
    fx = ws.fx
    checks: dict = {}
    static = scanner.classify(sym, index)
    checks["refs"] = {k: v[:8] for k, v in static["refs"].items()}
    t_static = time.monotonic()

    def done(verdict: str, reason: str, evidence: list[str]) -> Verdict:
        return Verdict(sym.key, sym.kind, verdict, reason, evidence[:8], checks, round(time.monotonic() - t0, 2))

    # Why short-circuit: a static use outside tests already decides "alive" whatever the dynamic checks say, and
    # the deletion run (import every module + tests) is ~90 % of the cost under background QoS (~13 s/symbol).
    # Dunders are called by the language (operators, isinstance via __subclasshook__, the descriptor protocol):
    # deleting one changes behaviour with no name anywhere in the repo (calibration: rich
    # RichRenderable.__subclasshook__ human-alive, oracle-dead before this rule)
    if sym.kind in ("method", "nested") and len(sym.name) > 4 and sym.name.startswith("__") and sym.name.endswith("__"):
        checks["dynamic"] = "skipped: dunder"
        return done("alive", f"dunder {sym.name} is called by the language", [f"{sym.file}:{sym.line}"])
    if sym.kind in ("constant", "variable") and sym.name in PYTEST_MAGIC_NAMES and "." not in sym.qualname:
        checks["dynamic"] = "skipped: pytest reads it by name"
        return done("alive", f"pytest reads module-level {sym.name} by name", [f"{sym.file}:{sym.line}"])
    if sym.kind in ("method", "nested") and DUCK_PROTOCOL_RE.match(sym.name):
        checks["dynamic"] = "skipped: duck-typed protocol name"
        return done("unsure", f"{sym.name} is a protocol hook an outside framework looks up by name", [f"{sym.file}:{sym.line}"])
    asv = _asv_discovered(ws.fx, sym, index)
    if asv:
        checks["dynamic"] = "skipped: asv benchmark"
        return done("alive", asv, [f"{sym.file}:{sym.line}"])
    if sym.name.startswith("pytest_") and sym.kind == "function":
        checks["dynamic"] = "skipped: pytest hook"
        return done("alive", "pytest hook (called by pytest by name)", [f"{sym.file}:{sym.line}"])
    if FRAMEWORK_READ_FILE_RE.search(sym.file) and sym.kind in ("variable", "constant", "function", "class"):
        checks["dynamic"] = "skipped: framework-read module"
        return done("unsure", f"module-level name in {Path(sym.file).name}, which a framework reads by name", [f"{sym.file}:{sym.line}"])
    registration = next((d for d in sym.decorators if not TRANSPARENT_DECORATORS.match(d.strip()) and REGISTRATION_WORDS.search(d)), None)
    if registration is not None:
        checks["dynamic"] = "skipped: registration decorator"
        return done("alive", f"registered by decorator @{registration}", [f"@{registration} at {sym.file}:{sym.start}"])
    if static["alive"] and static["nontest_use"]:
        checks["dynamic"] = "skipped: static use outside tests"
        return done("alive", static["alive"][0], static["alive"])
    checks["static_seconds"] = round(time.monotonic() - t_static, 2)
    target = ws.root / sym.file
    before_undefined = _pyflakes_undefined(target)
    failures: list[str] = []
    test_failures: list[str] = []
    # the baseline runs on the pristine tree, before the deletion: measured lazily inside it, the first symbol of
    # each selection was compared with its own broken run and could never show a new failure
    targets = ws.test_selection(sym) if run_tests else ()
    baseline = ws.test_baseline(targets) if run_tests else set()
    try:
        delete_symbol(target, sym)
        # in-process compile: the oracle and every fixture run CPython 3.12, so the grammar is the same
        try:
            compile(target.read_text(encoding="utf-8"), str(target), "exec")
            checks["compile"] = True
        except SyntaxError as exc:
            checks["compile"] = False
            failures.append(f"compile: {exc.msg} at line {exc.lineno}")
        if checks["compile"]:
            new_undef = _pyflakes_undefined(target) - before_undefined
            checks["pyflakes_new_undefined"] = sorted(new_undef)
            if sym.name in new_undef:
                failures.append(f"pyflakes: undefined name '{sym.name}' in {sym.file} after deletion")
            imp = ws.import_failures(ws.affected_modules(sym))
            new_imp = {m: e for m, e in imp.items() if m not in ws.import_baseline}
            checks["import_new_failures"] = dict(list(new_imp.items())[:5])
            if new_imp:
                mod, err = next(iter(new_imp.items()))
                failures.append(f"import {mod}: {err}")
            if run_tests and not failures:
                checks["test_targets"] = list(targets)
                fails, tail = ws.run_tests(targets)
                new_fails = sorted(fails - baseline)
                checks["tests_new_failures"] = new_fails[:10]
                checks["tests_tail"] = tail
                if new_fails:
                    test_failures = new_fails
                elif ran_no_tests(tail):
                    static["unsure"].append(f"the selected tests did not run ({tail.strip()[-60:]})")
    finally:
        ws.restore()

    if failures:
        return done("alive", failures[0], failures + static["alive"])
    for dec in sym.decorators:
        if not TRANSPARENT_DECORATORS.match(dec.strip()):
            static["unsure"].append(f"decorated by @{dec} (may register it) at {sym.file}:{sym.start}")
    if test_failures and static["nontest_use"]:
        return done("alive", f"tests fail: {test_failures[0]}", test_failures + static["alive"])
    if test_failures:
        return done("test_only", f"only tests break: {test_failures[0]}", test_failures + static["alive"])
    if static["alive"]:
        test_only = (
            all(is_test_path(e.rsplit(" at ", 1)[-1].split(":")[0]) for e in static["alive"] if " at " in e) and not static["nontest_use"]
        )
        return done("test_only" if test_only else "alive", static["alive"][0], static["alive"])
    if is_public_api(fx, sym):
        return done("unused_export", "library public API with no in-repo use", static["unsure"])
    duck = _duck_io_method(sym, index)
    if duck:
        return done("unsure", duck, static["unsure"])
    ext = _external_override(sym, index)
    if ext and sym.name in set(_external_method_names(ext)):
        return done("unsure", f"overrides a method of external base {ext}", static["unsure"])
    if static["unsure"]:
        return done("unsure", static["unsure"][0], static["unsure"])
    return done("dead", "no failure, no other occurrence of the name", [])


ASV_PREFIXES = ("time_", "timeraw_", "mem_", "peakmem_", "track_")
ASV_HOOKS = frozenset({"setup", "teardown", "setup_cache"})


def _asv_discovered(fx: Fixture, sym: Symbol, index: Index) -> str | None:
    """asv (airspeed velocity) imports every module under its benchmark_dir and runs, BY NAME PREFIX, the functions,
    methods and suite classes it finds there (calibration: rich's 8 *Suite classes were human-alive and oracle-dead
    once the data-file rule got strict)."""
    conf = fx.checkout / "asv.conf.json"
    if not conf.is_file():
        return None
    try:
        text = "\n".join(ln for ln in conf.read_text(encoding="utf-8").splitlines() if not ln.lstrip().startswith("//"))
        bench = str(json.loads(text).get("benchmark_dir", "benchmarks")).strip("./") or "benchmarks"
    except (OSError, ValueError, AttributeError):
        bench = "benchmarks"
    if not sym.file.startswith(bench + "/"):
        return None
    if sym.name.startswith(ASV_PREFIXES):
        return f"asv benchmark {sym.name} (discovered by name under {bench}/)"
    if sym.kind == "class":
        if any(
            s.parent_class == sym.qualname and s.name.startswith(ASV_PREFIXES)
            for s in index.by_key.values()
            if s.file == sym.file and s.kind == "method"
        ):
            return f"asv benchmark suite {sym.name} (its time_/mem_/track_ methods are discovered by name)"
    if sym.kind == "method" and sym.name in ASV_HOOKS:
        # a hook runs only for a suite asv runs: rich's SegmentSuite has no time_/mem_ method, so its setup is dead
        if any(
            s.parent_class == sym.parent_class and s.name.startswith(ASV_PREFIXES)
            for s in index.by_key.values()
            if s.file == sym.file and s.kind == "method"
        ):
            return f"asv {sym.name} hook of a benchmark suite"
    return None


def _duck_io_method(sym: Symbol, index: Index) -> str | None:
    """A file-protocol method of a class that defines another one is called by the stdlib (TextIOWrapper, print,
    shutil) on the object, through no name in the repo (calibration: click _FixupStream.seekable,
    ConsoleStream.writelines were human-alive, oracle-dead before this rule)."""
    if sym.kind != "method" or sym.name not in IO_PROTOCOL:
        return None
    siblings = {s.name for s in index.by_key.values() if s.kind == "method" and s.file == sym.file and s.parent_class == sym.parent_class}
    others = (siblings - {sym.name}) & IO_PROTOCOL
    if others:
        return f"file-protocol method of a file-like class (also defines {sorted(others)[0]})"
    return None


def _external_method_names(base: str) -> set[str]:
    """Method names of an external base, looked up by importing it in the ORACLE interpreter (stdlib only)."""
    mod, _, cls = base.rpartition(".")
    candidates = (
        [mod]
        if mod
        else [
            "builtins",
            "io",
            "textwrap",
            "logging",
            "argparse",
            "collections",
            "abc",
            "string",
            "json",
            "threading",
            "socketserver",
            "http.server",
            "html.parser",
            "cmd",
            "unittest",
            "ast",
            "enum",
            "typing",
            "codecs",
            "numbers",
        ]
    )
    out: set[str] = set()
    import importlib

    for m in candidates:
        try:
            obj = getattr(importlib.import_module(m), cls or base)
        except Exception:  # noqa: BLE001
            continue
        out |= set(dir(obj))
    if not out:
        return {"*"}  # unknown external base (third-party): treat every name as a possible override
    return out


# ---------------------------------------------------------------- sampling + CLI


def sample_keys(keys: list[str], n: int, seed: int = SEED) -> list[str]:
    keys = sorted(set(keys))
    if len(keys) <= n:
        return keys
    return sorted(random.Random(seed).sample(keys, n))


def grade_keys(fx: Fixture, keys: list[str], out: Path, run_tests: bool = True) -> dict[str, Verdict]:
    """Grade every key not already graded in *out* (a JSONL cache shared by every tool's sample)."""
    done: dict[str, Verdict] = {}
    if out.exists():
        for line in out.read_text().splitlines():
            if line.strip():
                d = json.loads(line)
                done[d["key"]] = Verdict(**d)
    todo = [k for k in keys if k not in done]
    if not todo:
        return {k: done[k] for k in keys if k in done}
    index = Index(inventory(fx.checkout))
    ws = Workspace(fx)
    scanner = Scanner(fx, fx.checkout)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "a", encoding="utf-8") as fh:
        for i, key in enumerate(todo, 1):
            sym = index.by_key.get(key)
            if sym is None:
                v = Verdict(key, "?", "error", "key not in the inventory of the pinned checkout")
            else:
                try:
                    v = grade(ws, scanner, sym, index, run_tests=run_tests)
                except Exception as exc:  # noqa: BLE001 - one bad symbol must not stop a run
                    ws.restore()
                    v = Verdict(key, sym.kind, "error", f"{type(exc).__name__}: {exc}")
            done[key] = v
            fh.write(json.dumps(v.as_dict()) + "\n")
            fh.flush()
            print(f"[{i}/{len(todo)}] {v.verdict:13s} {key}  ({v.reason[:90]})", file=sys.stderr, flush=True)
    return {k: done[k] for k in keys if k in done}


def main() -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--repo", required=True, choices=sorted(FIXTURES))
    ap.add_argument("--key", action="append", default=[], help="inventory key file::qualname (repeatable)")
    ap.add_argument("--no-tests", action="store_true")
    args = ap.parse_args()
    fx = FIXTURES[args.repo]
    res = grade_keys(fx, args.key, WORK / "deletion" / f"{fx.name}.jsonl", run_tests=not args.no_tests)
    for v in res.values():
        print(json.dumps(v.as_dict()))


if __name__ == "__main__":
    main()
