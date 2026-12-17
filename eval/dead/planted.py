"""Planted oracle (recall): inject dead code of known shapes into a copy of a fixture, run every tool, score.

Why planted code: a tool's precision can be bought by flagging nothing (main flags 0 symbols on click in the MCP
view), so recall must be measured on dead code whose deadness is known by construction. The plants cover the shapes
a dead-code finder must catch, nested defs included, and ALIVE CONTROLS: code that looks dead to a call graph
but is live (registry decorators, module-level f-string reads, closure registration, getattr / dict dispatch). The
controls are false-positive classes found by running main on real code; a tool that flags them is wrong.

Shapes and their expected category (the category a correct tool reports):
    private_helper, public_function (private module / application), unused_method, unused_class,
    orphaned_override, dead_after_refactor, unused_constant, unused_module, nested_def      -> dead
    public_function in a PUBLIC module of a library                                         -> unused_export
    unused_import                                                                            -> unused_import
    test_only (used only by a new test)                                                      -> test_only
    controls: registry_decorator, fstring_read, closure_registration, getattr_dispatch,
              dict_dispatch, framework_hook (a third-party registry calls it)               -> alive

Every plant is checked: its name is unique in the repo before planting (``git grep -w``), each modified module still
imports (or failed at baseline too), and afterwards the name occurs nowhere outside its own definition. A file whose
plants break its import is restored and its plants dropped (reported).

Usage (from the code-intel clone; GIT_CONFIG_GLOBAL=/dev/null):
    PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.planted run --repo click [--tools code-intel-main vulture-60 ...]
    PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.planted report
"""

from __future__ import annotations

import argparse
import ast
import json
import keyword
import os
import random
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path

from eval.dead.fixtures import FIXTURES, WORK, Fixture, git_env
from eval.dead.symbols import Index, inventory, tracked_py_files

DEFAULT_SEED = 20261216
#: DEAD_PLANT_SEED re-plants with another seed for an independent rerun; its copy, truth, flags and results carry the
#: seed in their names, so runs of two seeds can proceed side by side.
SEED = int(os.environ.get("DEAD_PLANT_SEED", DEFAULT_SEED))
_SEEDED = "" if SEED == DEFAULT_SEED else f"-s{SEED}"
DEFAULT_TOOLS = ("vulture-60", "vulture-100", "code-intel-main", "code-intel-base", "code-intel-proto8")
DEAD_SHAPES = (
    "private_helper",
    "public_function",
    "unused_method",
    "unused_class",
    "orphaned_override",
    "dead_after_refactor",
    "unused_constant",
    "unused_module",
    "nested_def",
)
CONTROL_SHAPES = (
    "registry_decorator",
    "fstring_read",
    "closure_registration",
    "getattr_dispatch",
    "dict_dispatch",
    "framework_hook",
    "private_constant_read",
)
PER_SHAPE = 6
CONTROLS_PER_SHAPE = 3
UNUSED_EXPORTS = 3  # libraries only: public functions in public modules (a separate stratum)
STDLIB_FOR_IMPORT = (
    "colorsys",
    "sched",
    "fractions",
    "statistics",
    "bisect",
    "heapq",
    "zlib",
    "difflib",
    "fnmatch",
    "calendar",
    "uuid",
    "graphlib",
    "netrc",
    "mailbox",
    "quopri",
    "wave",
    "chunk",
    "sndhdr",
)
_UNSAFE_BASES = re.compile(
    r"\b(TypedDict|NamedTuple|Enum|IntEnum|StrEnum|Flag|IntFlag|Protocol|Exception|"
    r"BaseException|Error|Warning|Model|Form|ModelForm|Field|type)\b"
)
RESULTS = WORK / "results"
TRUTH = WORK / "planted"
COPIES = WORK / "copies"


@dataclass
class Plant:
    id: str
    shape: str
    expected: str  # dead | unused_export | unused_import | test_only | alive
    keys: list[str]
    file: str
    line: int = 0
    keys_secondary: list[str] = field(default_factory=list)
    note: str = ""


# ------------------------------------------------------------------------------------------------ helpers


def _git(repo: Path, *args: str, check: bool = True) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, env=git_env(), check=check).stdout


def _module_name(fixture: Fixture, file: str) -> str | None:
    for root in fixture.pythonpath:
        prefix = "" if root in (".", "") else root.rstrip("/") + "/"
        if file.startswith(prefix) and file.endswith(".py"):
            dotted = file[len(prefix) : -3].replace("/", ".")
            return dotted.removesuffix(".__init__")
    return None


def _import_check(fixture: Fixture, root: Path, modules: list[str]) -> dict[str, str]:
    """module -> error ("" when it imports), each module in its own subprocess-free try (one process)."""
    code = (
        "import importlib, json, sys, warnings\n"
        "warnings.simplefilter('ignore')\n"
        "out = {}\n"
        "for m in json.loads(sys.argv[1]):\n"
        "    try:\n"
        "        importlib.import_module(m); out[m] = ''\n"
        "    except BaseException as e:\n"
        "        out[m] = f'{type(e).__name__}: {e}'[:200]\n"
        "print(json.dumps(out))\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(str(root / p) for p in fixture.pythonpath)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [str(fixture.python), "-c", code, json.dumps(modules)], cwd=root, capture_output=True, text=True, env=env, timeout=600
    )
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        return dict.fromkeys(modules, f"checker crashed: {proc.stderr[-300:]}")


def _tokens(repo: Path) -> Counter:
    """Word-token counts over every tracked text file (names must be unique before planting)."""
    counts: Counter = Counter()
    files = [p for p in _git(repo, "ls-files", "-z").split("\0") if p]
    for f in files:
        path = repo / f
        try:
            if path.stat().st_size > 2_000_000:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        counts.update(re.findall(r"\w+", text))
    return counts


def _vocabulary(repo: Path, files: list[str]) -> list[str]:
    """Words of the repo's own identifiers (code names only, not prose), so plant names read like the repo's."""
    words: Counter = Counter()
    for f in files:
        tree = _parse(repo, f)
        if tree is None:
            continue
        idents = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                idents.append(node.id)
            elif isinstance(node, ast.Attribute):
                idents.append(node.attr)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                idents.append(node.name)
            elif isinstance(node, ast.arg):
                idents.append(node.arg)
        for ident in idents:
            for w in re.split(r"_|(?<=[a-z])(?=[A-Z])", ident):
                w = w.lower()
                if 4 <= len(w) <= 9 and w.isalpha() and not keyword.iskeyword(w):
                    words[w] += 1
    import builtins

    names = set(dir(builtins))
    return sorted(w for w, c in words.items() if c >= 5 and w not in names)


class Namer:
    """Realistic names from the repo's own words that occur nowhere in the repo (checked again by git grep)."""

    def __init__(self, rng: random.Random, vocab: list[str], tokens: Counter) -> None:
        self.rng, self.vocab, self.tokens, self.used = rng, vocab, tokens, set()

    def _ok(self, name: str) -> bool:
        return name not in self.tokens and name not in self.used and not keyword.iskeyword(name)

    def snake(self, prefix: str = "_", words: int = 2, suffix_words: tuple[str, ...] = ()) -> str:
        for _ in range(1000):
            parts = self.rng.sample(self.vocab, words) + list(suffix_words)
            name = prefix + "_".join(parts)
            if self._ok(name):
                self.used.add(name)
                return name
        raise RuntimeError("no unique name")

    def upper(self, prefix: str = "_", words: int = 2) -> str:
        for _ in range(1000):
            name = prefix + "_".join(w.upper() for w in self.rng.sample(self.vocab, words))
            if self._ok(name):
                self.used.add(name)
                return name
        raise RuntimeError("no unique name")

    def camel(self, prefix: str = "_", words: int = 2) -> str:
        for _ in range(1000):
            name = prefix + "".join(w.capitalize() for w in self.rng.sample(self.vocab, words))
            if self._ok(name):
                self.used.add(name)
                return name
        raise RuntimeError("no unique name")

    def word(self) -> str:
        return self.rng.choice(self.vocab)


def _read(root: Path, file: str) -> str:
    return (root / file).read_text(encoding="utf-8")


def _write(root: Path, file: str, text: str) -> None:
    path = root / file
    tmp = path.with_name(path.name + ".plant-tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _main_guard_line(text: str) -> int | None:
    """First line of a top-level ``if __name__ == "__main__":`` block, if any."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    for stmt in tree.body:
        if isinstance(stmt, ast.If) and "__name__" in (ast.get_source_segment(text, stmt.test) or ""):
            return stmt.lineno
    return None


def _append_module(root: Path, file: str, block: str) -> None:
    """Add *block* at module level: at the end, or just before an ``if __name__ == "__main__":`` block (rich's demos),
    so the plant sits where a maintainer would write it and is still executed on import."""
    text = _read(root, file)
    if not text.endswith("\n"):
        text += "\n"
    guard = _main_guard_line(text)
    if guard is None:
        _write(root, file, text + "\n\n" + block.strip("\n") + "\n")
        return
    lines = text.splitlines(keepends=True)
    lines[guard - 1 : guard - 1] = [block.strip("\n") + "\n\n\n"]
    _write(root, file, "".join(lines))


def _insert_after(root: Path, file: str, line: int, block: str) -> None:
    lines = _read(root, file).splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    lines[line:line] = [block if block.endswith("\n") else block + "\n"]
    _write(root, file, "".join(lines))


def _indent(block: str, n: int) -> str:
    pad = " " * n
    return "".join(pad + ln if ln.strip() else ln for ln in block.splitlines(keepends=True))


def _parse(root: Path, file: str) -> ast.Module | None:
    try:
        return ast.parse(_read(root, file))
    except (SyntaxError, UnicodeDecodeError, ValueError):
        return None


# ------------------------------------------------------------------------------------------------ hosts


@dataclass
class Hosts:
    modules: list[str]  # importable package modules (no __init__.py, no __main__ block)
    private: list[str]  # modules whose deadness is not hidden by a library's public API
    public: list[str]  # public modules of a library (unused-export stratum)
    tests: list[str]  # existing test files for the test-only shape
    tokens: Counter


def _is_private_module(fixture: Fixture, file: str) -> bool:
    rel = file
    for pkg in fixture.packages:
        if file.startswith(pkg.rstrip("/") + "/"):
            rel = file[len(pkg.rstrip("/")) + 1 :]
            break
    parts = rel[:-3].split("/")
    return any(p.startswith("_") and p not in ("__init__", "__main__") for p in parts)


def find_hosts(fixture: Fixture, root: Path) -> Hosts:
    files = tracked_py_files(root)
    cands = []
    for f in files:
        if not any(f.startswith(p.rstrip("/") + "/") for p in fixture.packages):
            continue
        name = Path(f).name
        if name in ("__init__.py", "__main__.py") or name.startswith("test") or name == "conftest.py":
            continue
        if any(
            seg in f.split("/") for seg in ("tests", "test", "testing", "migrations", "locale", "templates", "fixtures", "gis", "postgres")
        ):
            continue
        if len(_read(root, f)) < 200:
            continue
        cands.append(f)
    mods = {f: _module_name(fixture, f) for f in cands}
    status = _import_check(fixture, root, [m for m in mods.values() if m])
    importable = sorted(f for f, m in mods.items() if m and status.get(m) == "")
    if fixture.kind == "library":
        private = [f for f in importable if _is_private_module(fixture, f)]
        public = [f for f in importable if not _is_private_module(fixture, f)]
    else:
        private, public = list(importable), []
    test_dir = fixture.tests.rstrip("/") + "/"
    tests = sorted(f for f in files if f.startswith(test_dir) and Path(f).name.startswith("test_") and "__name__ ==" not in _read(root, f))
    return Hosts(importable, private, public, tests, _tokens(root))


# ------------------------------------------------------------------------------------------------ planting


class Planter:
    def __init__(self, fixture: Fixture, root: Path) -> None:
        self.fx, self.root = fixture, root
        self.rng = random.Random(SEED)
        self.hosts = find_hosts(fixture, root)
        self.vocab = _vocabulary(root, self.hosts.modules)
        self.namer = Namer(self.rng, self.vocab, self.hosts.tokens)
        self.plants: list[Plant] = []
        self.modified: set[str] = set()
        self.new_files: set[str] = set()
        self.problems: list[str] = []
        self._n = Counter()

    def _id(self, shape: str) -> str:
        self._n[shape] += 1
        return f"{shape}-{self._n[shape]:02d}"

    def _pick(self, pool: list[str]) -> str:
        return self.rng.choice(pool)

    def _rel_key(self, file: str, qual: str) -> str:
        return f"{file}::{qual}"

    def add(self, shape: str, expected: str, file: str, keys: list[str], secondary: list[str] | None = None, note: str = "") -> None:
        self.plants.append(Plant(self._id(shape), shape, expected, keys, file, 0, secondary or [], note))
        self.modified.add(file)

    # ---- dead shapes

    def private_helper(self) -> None:
        f = self._pick(self.hosts.modules)
        name = self.namer.snake("_")
        a = self.namer.word()
        _append_module(
            self.root,
            f,
            f'def {name}({a}):\n    """Return {a} unchanged unless it is empty."""\n    if not {a}:\n        return None\n    return {a}\n',
        )
        self.add("private_helper", "dead", f, [self._rel_key(f, name)])

    def public_function(self, public_module: bool = False) -> None:
        pool = self.hosts.public if public_module else self.hosts.private
        f = self._pick(pool)
        name = self.namer.snake("", 2)
        a, b = self.namer.word(), self.namer.word()
        if a == b:
            b = b + "s"
        _append_module(
            self.root,
            f,
            f'def {name}({a}, {b}=None):\n    """Combine {a} and {b}."""\n    return ({a}, {b}) if {b} is not None else ({a},)\n',
        )
        expected = "unused_export" if public_module else "dead"
        self.add("public_function", expected, f, [self._rel_key(f, name)], note="public module of a library" if public_module else "")

    def _classes(self, files: list[str], need_method: bool = False) -> list[tuple[str, ast.ClassDef]]:
        out = []
        for f in files:
            tree = _parse(self.root, f)
            if tree is None:
                continue
            text = _read(self.root, f)
            for node in tree.body:
                if not isinstance(node, ast.ClassDef) or node.decorator_list:
                    continue
                bases = " ".join(ast.get_source_segment(text, b) or "" for b in node.bases)
                if _UNSAFE_BASES.search(bases) or any(k.arg == "metaclass" for k in node.keywords):
                    continue
                if "__init_subclass__" in text or "__slots__" in text:
                    continue
                if not node.body or node.body[0].lineno == node.lineno:
                    continue
                if self.hosts.tokens[node.name] < 2:  # used somewhere besides its definition
                    continue
                if need_method and not self._overridable(node):
                    continue
                out.append((f, node))
        return out

    @staticmethod
    def _overridable(class_def: ast.ClassDef) -> list[ast.FunctionDef]:
        return [
            n
            for n in class_def.body
            if isinstance(n, ast.FunctionDef)
            and not n.decorator_list
            and not (n.name.startswith("__") and n.name.endswith("__"))
            and n.args.args
            and n.args.args[0].arg == "self"
        ]

    def unused_method(self) -> None:
        f, cls = self.rng.choice(self._classes(self.hosts.modules))
        # private name: a private method is never a library's public API, whatever its module
        name = self.namer.snake("_")
        indent = cls.body[0].col_offset
        a = self.namer.word()
        block = _indent(f'\ndef {name}(self, {a}):\n    """Return {a} for this instance."""\n    return {a}\n', indent)
        _insert_after(self.root, f, cls.end_lineno or cls.lineno, block)
        self.add("unused_method", "dead", f, [self._rel_key(f, f"{cls.name}.{name}")])

    def unused_class(self) -> None:
        f = self._pick(self.hosts.modules)
        name = self.namer.camel("_")
        meth = self.namer.snake("", 1, ("value",))
        _append_module(
            self.root,
            f,
            f'class {name}:\n    """A holder for one value."""\n\n'
            f"    def __init__(self, value):\n        self.value = value\n\n"
            f"    def {meth}(self):\n        return self.value\n",
        )
        self.add("unused_class", "dead", f, [self._rel_key(f, name)], [self._rel_key(f, f"{name}.{meth}")])

    def orphaned_override(self) -> None:
        f, cls = self.rng.choice(self._classes(self.hosts.modules, need_method=True))
        m = self.rng.choice(self._overridable(cls))
        name = self.namer.camel("_" + cls.name.lstrip("_"), 1)
        _append_module(
            self.root,
            f,
            f'class {name}({cls.name}):\n    """{cls.name} with one override."""\n\n'
            f"    def {m.name}(self, *args, **kwargs):\n"
            f"        return super().{m.name}(*args, **kwargs)\n",
        )
        self.add(
            "orphaned_override",
            "dead",
            f,
            [self._rel_key(f, name)],
            [self._rel_key(f, f"{name}.{m.name}")],
            note=f"overrides {cls.name}.{m.name}",
        )

    def unused_constant(self, public: bool) -> None:
        f = self._pick(self.hosts.private)
        name = self.namer.upper("" if public else "_")
        value = self.rng.choice(['"default"', "42", "0.25", "(1, 2, 3)", '"utf-8"'])
        _append_module(self.root, f, f"{name} = {value}\n")
        self.add("unused_constant", "dead", f, [self._rel_key(f, name)], note="public UPPER name" if public else "private UPPER name")

    def unused_module(self) -> None:
        f0 = self._pick(self.hosts.modules)
        pkg_dir = str(Path(f0).parent)
        stem = self.namer.snake("_", 2)
        f = f"{pkg_dir}/{stem}.py"
        a, b = self.namer.snake("_", 2), self.namer.snake("", 2)
        const = self.namer.upper("_")
        body = (
            f'"""Helpers for {stem.strip("_").replace("_", " ")}."""\n\n{const} = 8\n\n\n'
            f"def {a}(value):\n    return value[:{const}]\n\n\n"
            f"def {b}(values):\n    return [{a}(v) for v in values]\n"
        )
        (self.root / f).write_text(body, encoding="utf-8")
        self.new_files.add(f)
        self.add("unused_module", "dead", f, [self._rel_key(f, a), self._rel_key(f, b)], [self._rel_key(f, const)])

    def nested_def(self) -> None:
        live = []
        for f in self.hosts.modules:
            tree = _parse(self.root, f)
            if tree is None:
                continue
            for node in tree.body:
                if (
                    isinstance(node, ast.FunctionDef)
                    and not node.decorator_list
                    and node.body
                    and node.body[0].lineno > node.lineno
                    and self.hosts.tokens[node.name] >= 2
                ):
                    live.append((f, node))
        f, fn = self.rng.choice(live)
        first = fn.body[0]
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
            after = first.end_lineno or first.lineno
            indent = first.col_offset
        else:
            decorators = getattr(first, "decorator_list", [])
            after = min([d.lineno for d in decorators] + [first.lineno]) - 1
            indent = first.col_offset
        name = self.namer.snake("_")
        block = _indent(f"def {name}(item):\n    return item\n\n", indent)
        _insert_after(self.root, f, after, block)
        self.add("nested_def", "dead", f, [self._rel_key(f, f"{fn.name}.<locals>.{name}")], note=f"inside {fn.name}")

    def dead_after_refactor(self, budget: int) -> int:
        """Delete the only caller of existing functions; returns how many were planted."""
        cands = []
        for s in inventory(self.root, self.hosts.modules):
            if s.kind not in ("function", "method") or s.name.startswith("__") or s.decorators:
                continue
            if self.hosts.tokens[s.name] != 2:
                continue
            if self.fx.kind == "library" and not s.name.startswith("_") and not _is_private_module(self.fx, s.file):
                continue
            cands.append(s)
        self.rng.shuffle(cands)
        done = 0
        for s in cands:
            if done >= budget:
                break
            hits = [h for h in _git(self.root, "grep", "-n", "-w", "-I", "-e", s.name, check=False).splitlines() if h]
            refs = []
            for h in hits:
                file, line, _ = h.split(":", 2)
                if file == s.file and s.start <= int(line) <= s.end:
                    continue
                refs.append((file, int(line)))
            if len(refs) != 1:
                continue
            file, line = refs[0]
            if file not in self.hosts.modules:  # the one use must be package code, not a test or a doc
                continue
            if self._remove_call(file, line, s.name):
                self.add("dead_after_refactor", "dead", s.file, [s.key], note=f"only caller removed at {file}:{line}")
                self.modified.add(file)
                done += 1
        return done

    def _remove_call(self, file: str, line: int, name: str) -> bool:
        text = _read(self.root, file)
        tree = _parse(self.root, file)
        if tree is None:
            return False
        parents: dict[int, ast.AST] = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[id(child)] = node
        target = None
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and node.lineno <= line <= (node.end_lineno or node.lineno):
                fn = node.func
                if (isinstance(fn, ast.Name) and fn.id == name) or (isinstance(fn, ast.Attribute) and fn.attr == name):
                    target = node
                    break
        if target is None:
            return False
        # never touch decorators, defaults, or class bases
        p = parents.get(id(target))
        node: ast.AST = target
        while p is not None and not isinstance(p, ast.stmt):
            node, p = p, parents.get(id(p))
        if isinstance(p, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return False
        lines = text.splitlines(keepends=True)
        expr = target
        if isinstance(parents.get(id(target)), ast.Await):
            expr = parents[id(target)]
        stmt = p
        if isinstance(stmt, ast.Expr) and stmt.value is expr:
            first = lines[stmt.lineno - 1]
            last = lines[(stmt.end_lineno or stmt.lineno) - 1]
            if first[: stmt.col_offset].strip() or last[stmt.end_col_offset :].strip():
                return False
            new = [*lines[: stmt.lineno - 1], " " * stmt.col_offset + "pass\n", *lines[stmt.end_lineno :]]
        else:
            assert isinstance(expr, ast.expr)
            sl, sc = expr.lineno, expr.col_offset
            el = expr.end_lineno or sl
            ec = expr.end_col_offset if expr.end_col_offset is not None else sc
            if sl == el:
                ln = lines[sl - 1]
                new_line = ln[:sc] + "None" + ln[ec:]
                new = [*lines[: sl - 1], new_line, *lines[sl:]]
            else:
                head = lines[sl - 1][:sc] + "None" + lines[el - 1][ec:]
                new = [*lines[: sl - 1], head, *lines[el:]]
        candidate = "".join(new)
        try:
            ast.parse(candidate)
        except SyntaxError:
            return False
        _write(self.root, file, candidate)
        return True

    def unused_import(self) -> None:
        for _ in range(200):
            f = self._pick(self.hosts.modules)
            tree = _parse(self.root, f)
            text = _read(self.root, f)
            imports = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))] if tree else []
            if not imports:
                continue
            mod = self.rng.choice(STDLIB_FOR_IMPORT)
            if re.search(rf"\b{mod}\b", text) or (f, mod) in {
                (p.file, p.keys[0].split("::")[1]) for p in self.plants if p.shape == "unused_import"
            }:
                continue
            try:
                __import__(mod)
            except ImportError:
                continue
            _insert_after(self.root, f, imports[-1].end_lineno or imports[-1].lineno, f"import {mod}\n")
            self.add("unused_import", "unused_import", f, [self._rel_key(f, mod)])
            return
        self.problems.append("unused_import: no host found")

    def test_only(self) -> None:
        f = self._pick(self.hosts.private)
        mod = _module_name(self.fx, f)
        name = self.namer.snake("", 2)
        test_file = self._pick(self.hosts.tests)
        _append_module(self.root, f, f'def {name}(text):\n    """Normalise whitespace in text."""\n    return " ".join(text.split())\n')
        _append_module(
            self.root, test_file, f'def test_{name}():\n    from {mod} import {name}\n\n    assert {name}("  a   b ") == "a b"\n'
        )
        self.add("test_only", "test_only", f, [self._rel_key(f, name)], note=f"used only by {test_file}")
        self.modified.add(test_file)

    # ---- alive controls

    def registry_decorator(self) -> None:
        f = self._pick(self.hosts.private)
        reg, deco = self.namer.upper("_", 2), self.namer.snake("_register_", 1)
        h1, h2, run = self.namer.snake("_", 2), self.namer.snake("_", 2), self.namer.snake("_run_", 1)
        _append_module(
            self.root,
            f,
            f"{reg} = {{}}\n\n\ndef {deco}(name):\n    def deco(fn):\n"
            f"        {reg}[name] = fn\n        return fn\n\n    return deco\n\n\n"
            f'@{deco}("first")\ndef {h1}(value):\n    return value\n\n\n'
            f'@{deco}("second")\ndef {h2}(value):\n    return value\n\n\n'
            f"def {run}(value):\n"
            f"    return [fn(value) for _, fn in sorted({reg}.items())]\n\n\n"
            f"{run}(0)\n",
        )
        self.add(
            "registry_decorator", "alive", f, [self._rel_key(f, h1), self._rel_key(f, h2)], [self._rel_key(f, deco), self._rel_key(f, run)]
        )

    def fstring_read(self) -> None:
        f = self._pick(self.hosts.private)
        prefix, tag, fn = self.namer.upper("", 2), self.namer.upper("", 2), self.namer.snake("_", 2)
        _append_module(
            self.root,
            f,
            f'{prefix} = "{self.namer.word()}"\n{tag} = f"{{{prefix}}}-tag"\n\n\n'
            f'def {fn}(name):\n    return f"{{{tag}}}:{{name}}"\n\n\n{fn}("init")\n',
        )
        self.add("fstring_read", "alive", f, [self._rel_key(f, prefix)], [self._rel_key(f, tag), self._rel_key(f, fn)])

    def closure_registration(self) -> None:
        f = self._pick(self.hosts.private)
        outer, inner = self.namer.snake("_install_", 1), self.namer.snake("_on_", 1)
        if self._n["closure_registration"] % 2 == 0:
            block = (
                f"def {outer}(hooks):\n    def {inner}(event):\n        return event\n\n"
                f"    hooks.append({inner})\n    return hooks\n\n\n{outer}([])\n"
            )
        else:
            block = (
                f"def {outer}(tools):\n    def tool(fn):\n"
                f"        tools[fn.__name__] = fn\n        return fn\n\n"
                f"    @tool\n    def {inner}(value):\n        return value\n\n"
                f"    return tools\n\n\n{outer}({{}})\n"
            )
        _append_module(self.root, f, block)
        self.add("closure_registration", "alive", f, [self._rel_key(f, f"{outer}.<locals>.{inner}"), self._rel_key(f, outer)])

    def getattr_dispatch(self) -> None:
        f = self._pick(self.hosts.private)
        cls = self.namer.camel("_", 2)
        h1, h2 = self.namer.snake("_handle_", 2), self.namer.snake("_handle_", 2)
        w1, w2 = h1.removeprefix("_handle_"), h2.removeprefix("_handle_")
        _append_module(
            self.root,
            f,
            f"class {cls}:\n    def dispatch(self, kind, value):\n"
            f'        return getattr(self, "_handle_" + kind)(value)\n\n'
            f"    def {h1}(self, value):\n        return value\n\n"
            f"    def {h2}(self, value):\n        return value\n\n\n"
            f'{cls}().dispatch("{w1}", 1)\n',
        )
        self.add("getattr_dispatch", "alive", f, [self._rel_key(f, f"{cls}._handle_{w1}"), self._rel_key(f, f"{cls}._handle_{w2}")])

    def dict_dispatch(self) -> None:
        f = self._pick(self.hosts.private)
        a1, a2 = self.namer.snake("_", 2), self.namer.snake("_", 2)
        table, run = self.namer.upper("_", 2), self.namer.snake("_run_", 1)
        _append_module(
            self.root,
            f,
            f"def {a1}(value):\n    return value\n\n\ndef {a2}(value):\n    return value\n\n\n"
            f'{table} = {{"first": {a1}, "second": {a2}}}\n\n\n'
            f"def {run}(name, value):\n    return {table}[name](value)\n\n\n"
            f'{run}("first", 1)\n',
        )
        self.add("dict_dispatch", "alive", f, [self._rel_key(f, a1), self._rel_key(f, a2)], [self._rel_key(f, run)])

    _FRAMEWORK_HOOKS = (
        (  # Flask: a blueprint route shortcut and an error handler
            "from flask import Blueprint\n\n{obj} = Blueprint({word!r}, __name__)\n\n\n",
            '@{obj}.get("/{word}")\ndef {h1}():\n    return "ok"\n\n\n',
            '@{obj}.errorhandler(404)\ndef {h2}(error):\n    return "missing", 404\n',
        ),
        (  # pluggy hook implementation and a Django template filter
            "import pluggy\nfrom django import template\n\n{obj} = pluggy.HookimplMarker({word!r})\nregister = template.Library()\n\n\n",
            "@{obj}\ndef {h1}(config):\n    return config\n\n\n",
            "@register.filter\ndef {h2}(value):\n    return value\n",
        ),
        (  # Celery task on an app object not named app, and a FastAPI router not named router
            "from celery import Celery\nfrom fastapi import APIRouter\n\n{obj} = Celery({word!r})\napi = APIRouter()\n\n\n",
            "@{obj}.task\ndef {h1}(order_id):\n    return order_id\n\n\n",
            '@api.post("/{word}")\ndef {h2}():\n    return []\n',
        ),
    )

    def framework_hook(self, i: int) -> None:
        """A new private module whose two functions only a third-party framework calls (not installed: never imported)."""
        f0 = self._pick(self.hosts.private)
        f = f"{Path(f0).parent}/{self.namer.snake('_', 2)}.py"
        obj, word = self.namer.snake("", 1), self.namer.snake("", 1)
        h1, h2 = self.namer.snake("", 2), self.namer.snake("", 2)
        head, one, two = self._FRAMEWORK_HOOKS[i % len(self._FRAMEWORK_HOOKS)]
        (self.root / f).write_text(
            "".join(part.format(obj=obj, word=word, h1=h1, h2=h2) for part in (head, one, two)),
            encoding="utf-8",
        )
        self.new_files.add(f)
        self.add("framework_hook", "alive", f, [self._rel_key(f, h1), self._rel_key(f, h2)])

    def private_constant_read(self, i: int) -> None:
        """A private module constant that live code reads: in an f-string in its own module, or by ``from m import _X``
        or ``getattr(m, "_X")`` in a new sibling module. Each reader runs on import, like the other controls; the
        constant's module imports the sibling just after defining the constant, so the sibling is reached and the
        import works whichever module loads first. A reader nothing runs would make the constant dead. A tool must not
        call the constant or its reader dead."""
        f = self._pick(self.hosts.private)
        const, fn = self.namer.upper("_", 2), self.namer.snake("_", 2)
        _append_module(self.root, f, f'{const} = "{self.namer.word()}"\n')
        if i % 3 == 0:
            _append_module(self.root, f, f'\n\ndef {fn}(name):\n    return f"{{{const}}}:{{name}}"\n\n\n{fn}("init")\n')
            self.add("private_constant_read", "alive", f, [self._rel_key(f, const), self._rel_key(f, fn)], note="read in an f-string")
            return
        mod = _module_name(self.fx, f) or ""
        name = self.namer.snake("_", 2)
        reader = f"{Path(f).parent}/{name}.py"
        body = (
            f"from {mod} import {const}\n\n\ndef {fn}():\n    return {const}\n\n\n{fn}()\n"
            if i % 3 == 1
            else f'import {mod} as _host\n\n\ndef {fn}():\n    return getattr(_host, "{const}")\n\n\n{fn}()\n'
        )
        (self.root / reader).write_text(body, encoding="utf-8")
        _append_module(self.root, f, f"import {mod.rpartition('.')[0]}.{name}  # noqa: E402,F401  runs {fn} on import\n")
        self.new_files.add(reader)
        self.modified.add(reader)
        how = "imported by name" if i % 3 == 1 else "read by getattr on its module"
        keys = [self._rel_key(f, const), self._rel_key(reader, fn)]
        self.add("private_constant_read", "alive", f, keys, note=f"{how} in {reader}, which {f} imports")

    # ---- driver

    def plant_all(self) -> None:
        for _ in range(PER_SHAPE):
            self.private_helper()
            self.public_function()
            self.unused_method()
            self.unused_class()
            self.orphaned_override()
            self.unused_module()
            self.nested_def()
            self.unused_import()
            self.test_only()
        for i in range(PER_SHAPE):
            self.unused_constant(public=i % 2 == 1)
        if self.fx.kind == "library" and self.hosts.public:
            for _ in range(UNUSED_EXPORTS):
                self.public_function(public_module=True)
        got = self.dead_after_refactor(PER_SHAPE)
        if got < PER_SHAPE:
            self.problems.append(f"dead_after_refactor: only {got}/{PER_SHAPE} candidates with exactly one caller")
        for _ in range(CONTROLS_PER_SHAPE):
            self.registry_decorator()
            self.fstring_read()
            self.closure_registration()
            self.getattr_dispatch()
            self.dict_dispatch()
        for i in range(CONTROLS_PER_SHAPE):  # after the other plants, so their random draws are unchanged
            self.framework_hook(i)
        for i in range(CONTROLS_PER_SHAPE):  # last, for the same reason
            self.private_constant_read(i)


# ------------------------------------------------------------------------------------------------ validation


def validate(pl: Planter, baseline_root: Path) -> None:
    """Compile + import every modified module; restore files whose plants break them; locate every key."""
    root, fx = pl.root, pl.fx
    broken: set[str] = set()
    for f in sorted(pl.modified):
        try:  # byte-compile in memory: nothing is written into the copy
            compile(_read(root, f), f, "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as exc:
            broken.add(f)
            pl.problems.append(f"compile failed, plants dropped: {f}: {str(exc)[:200]}")
    mods = {f: _module_name(fx, f) for f in pl.modified if f not in broken and not f.startswith(fx.tests)}
    mods = {f: m for f, m in mods.items() if m}
    after = _import_check(fx, root, sorted(set(mods.values())))
    before = _import_check(fx, baseline_root, sorted(set(mods.values())))
    for f, m in mods.items():
        if after.get(m) and not before.get(m, "x"):
            broken.add(f)
            pl.problems.append(f"import broke, plants dropped: {m}: {after[m]}")
    for f in broken:
        if f in pl.new_files:
            _git(root, "rm", "-q", "--cached", "--force", "--", f, check=False)
            (root / f).unlink(missing_ok=True)
        else:
            _git(root, "checkout", "HEAD", "--", f)
    pl.plants = [p for p in pl.plants if p.file not in broken and not any(k.split("::")[0] in broken for k in p.keys)]
    # test-only plants also need their test file intact
    pl.plants = [p for p in pl.plants if not (p.shape == "test_only" and p.note.split()[-1] in broken)]
    index = Index(inventory(root))
    kept = []
    for p in pl.plants:
        syms = [s for k in p.keys if (s := index.by_key.get(k)) is not None]
        if len(syms) != len(p.keys):
            pl.problems.append(f"{p.id}: key not in inventory after planting: {p.keys}")
            continue
        p.line = syms[0].line
        kept.append(p)
    pl.plants = kept


def uniqueness_check(pl: Planter) -> None:
    """A planted name may occur only inside its own definition (dead by construction)."""
    index = Index(inventory(pl.root))
    for p in pl.plants:
        if p.expected == "alive" or p.shape in ("dead_after_refactor", "unused_import"):
            continue
        for k in p.keys:
            s = index.by_key[k]
            hits = [h for h in _git(pl.root, "grep", "-n", "-w", "-I", "-e", s.name, check=False).splitlines() if h]
            outside = []
            for h in hits:
                file, line, _ = h.split(":", 2)
                if file == s.file and s.start <= int(line) <= s.end:
                    continue
                if p.shape == "unused_module" and file == s.file:
                    continue  # the module's own functions call each other; the module is dead as a whole
                if p.shape == "test_only" and file == p.note.split()[-1]:
                    continue
                outside.append(h)
            if outside:
                pl.problems.append(f"{p.id}: {s.name} referenced outside its definition: {outside[:2]}")


# ------------------------------------------------------------------------------------------------ copy + run + score


def make_copy(fx: Fixture) -> Path:
    path = COPIES / f"{fx.name}-planted{_SEEDED}"
    COPIES.mkdir(parents=True, exist_ok=True)
    if path.exists():
        _git(fx.checkout, "worktree", "remove", "--force", str(path), check=False)
        if path.exists():  # a stale directory git no longer knows; it lives under work/copies/ only
            subprocess.run(["rm", "-rf", str(path)], check=True)
        _git(fx.checkout, "worktree", "prune", check=False)
    _git(fx.checkout, "worktree", "add", "--detach", "--force", str(path), fx.sha)
    return path


def plant(fx: Fixture) -> tuple[Path, list[Plant], list[str]]:
    copy = make_copy(fx)
    pl = Planter(fx, copy)
    pl.plant_all()
    _git(copy, "add", "-A")  # new modules must be tracked: the inventory and code-intel's walker use git ls-files
    validate(pl, fx.checkout)
    uniqueness_check(pl)
    _git(copy, "add", "-A")
    TRUTH.mkdir(parents=True, exist_ok=True)
    (TRUTH / f"{fx.name}{_SEEDED}-truth.json").write_text(
        json.dumps(
            {
                "repo": fx.name,
                "sha": fx.sha,
                "seed": SEED,
                "plants": [asdict(p) for p in pl.plants],
                "problems": pl.problems,
                "hosts": {"modules": len(pl.hosts.modules), "private": len(pl.hosts.private), "public": len(pl.hosts.public)},
            },
            indent=1,
        )
    )
    return copy, pl.plants, pl.problems


def _wait_for_load(limit: float = 20.0, max_wait: int = 1200) -> float:
    waited = 0
    while os.getloadavg()[0] > limit and waited < max_wait:
        print(f"  load {os.getloadavg()[0]:.1f} > {limit}; waiting 60 s", flush=True)
        time.sleep(60)
        waited += 60
    return os.getloadavg()[0]


def score(plants: list[Plant], flags_by_tool: dict[str, list]) -> dict:
    out: dict = {}
    for tool, flags in flags_by_tool.items():
        conf = {f.key for f in flags if f.key and f.tier == "confirmed"}
        poss = {f.key for f in flags if f.key and f.tier == "possibly"}
        test_only_keys = {f.key for f in flags if f.key and f.tier == "possibly" and f.detail == "test_only"}
        per_shape: dict = defaultdict(lambda: {"n": 0, "confirmed": 0, "any": 0})
        misses, dead_n, dead_c, dead_a = [], 0, 0, 0
        controls = {"n": 0, "flagged_confirmed": 0, "flagged_any": 0, "flagged_ids": []}
        test_only = {"n": 0, "found": 0, "wrongly_confirmed_dead": 0}
        imports = {"n": 0, "found": 0}
        exports = {"n": 0, "flagged_confirmed": 0, "flagged_any": 0}
        for p in plants:
            c = all(k in conf for k in p.keys)
            a = all(k in conf or k in poss for k in p.keys)
            if p.expected == "alive":
                controls["n"] += 1
                hit_c = any(k in conf for k in p.keys)
                hit_a = any(k in conf or k in poss for k in p.keys)
                controls["flagged_confirmed"] += hit_c
                controls["flagged_any"] += hit_a
                if hit_a:
                    controls["flagged_ids"].append(p.id + (" (confirmed)" if hit_c else " (possibly)"))
                s = per_shape[p.shape]
                s["n"] += 1
                s["confirmed"] += hit_c
                s["any"] += hit_a
                continue
            if p.expected == "test_only":
                test_only["n"] += 1
                test_only["found"] += all(k in test_only_keys for k in p.keys)
                test_only["wrongly_confirmed_dead"] += any(k in conf for k in p.keys)
                continue
            if p.expected == "unused_import":
                imports["n"] += 1
                imports["found"] += c
                continue
            if p.expected == "unused_export":
                exports["n"] += 1
                exports["flagged_confirmed"] += c
                exports["flagged_any"] += a
                continue
            s = per_shape[p.shape]
            s["n"] += 1
            s["confirmed"] += c
            s["any"] += a
            dead_n += 1
            dead_c += c
            dead_a += a
            if not c:
                misses.append(p.id)
        out[tool] = {
            "recall_confirmed": round(dead_c / dead_n, 3) if dead_n else None,
            "recall_any": round(dead_a / dead_n, 3) if dead_n else None,
            "n_dead": dead_n,
            "found_confirmed": dead_c,
            "found_any": dead_a,
            "per_shape": dict(per_shape),
            "controls_fp_confirmed": round(controls["flagged_confirmed"] / controls["n"], 3) if controls["n"] else None,
            "controls_fp_any": round(controls["flagged_any"] / controls["n"], 3) if controls["n"] else None,
            "controls": controls,
            "test_only": test_only,
            "unused_import": imports,
            "unused_export": exports,
            "misses": misses,
        }
    return out


def _run_tool_isolated(tool: str, copy: Path, tag: str, index: Index) -> list:
    """``tools.run_tool`` with the graph DB in its OWN directory.

    Why: ``code-intel build`` writes graph.pickle, manifest.json and the BM25 files next to the DB, so two builds whose
    DBs share work/db/ race on graph.pickle.tmp (seen 02:10: a planted build died with FileNotFoundError while a
    history build ran). Finished DBs are not corrupted (Kuzu is loaded from the in-memory graph), but builds crash.
    The flags cache path is the same as run_tool's, so later readers find the result.
    """
    from eval.dead.tools import CODE_INTEL_TOOLS, build_code_intel, code_intel_flags, extract_code_intel, run_tool

    if tool not in CODE_INTEL_TOOLS:
        return run_tool(tool, copy, tag, index, cache=False)
    db = WORK / "db" / f"{tag}.{tool}" / "graph.db"
    log = WORK / "logs" / f"{tag}.{tool}.build.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    build_code_intel(tool, copy, db, log)
    flags = code_intel_flags(tool, extract_code_intel(tool, db), index)
    cache_file = WORK / "flags" / f"{tag}.{tool}.json"
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps([f.as_dict() for f in flags], indent=0))
    return flags


def run(repo: str, tools: tuple[str, ...]) -> dict:
    fx = FIXTURES[repo]
    t0 = time.monotonic()
    copy, plants, problems = plant(fx)
    print(
        f"[{repo}] planted {len(plants)} ({Counter(p.shape for p in plants)}) in {time.monotonic() - t0:.0f}s; problems: {len(problems)}",
        flush=True,
    )
    for pr in problems:
        print("   problem:", pr, flush=True)
    index = Index(inventory(copy))
    tag = f"{repo}-planted{_SEEDED}@{fx.sha}"
    flags_by_tool, timings = {}, {}
    for tool in tools:
        if tool.startswith("ci-") and repo == "django":
            print(f"  load before {tool}: {_wait_for_load():.1f}", flush=True)
        t = time.monotonic()
        flags_by_tool[tool] = _run_tool_isolated(tool, copy, tag, index)
        timings[tool] = round(time.monotonic() - t, 1)
        print(f"  {tool}: {len(flags_by_tool[tool])} flags in {timings[tool]}s", flush=True)
    result = {
        "repo": repo,
        "sha": fx.sha,
        "n_plants": len(plants),
        "n_by_expected": dict(Counter(p.expected for p in plants)),
        "per_tool": score(plants, flags_by_tool),
        "seconds": timings,
        "problems": problems,
    }
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"planted-{repo}{_SEEDED}.json").write_text(json.dumps(result, indent=1))
    return result


def rescore(repo: str, rerun: tuple[str, ...] = ("vulture-60", "vulture-100")) -> dict:
    """Re-score an existing planted copy: re-run the cheap tools in *rerun*, reuse every other tool's cached flags.

    For a change to a runner (e.g. vulture's exclude list) without re-planting or rebuilding graphs.
    """
    from eval.dead.tools import current_names, flags_cache, load_flags, run_tool

    fx = FIXTURES[repo]
    copy = COPIES / f"{repo}-planted"
    truth = json.loads((TRUTH / f"{repo}-truth.json").read_text())
    plants = [Plant(**p) for p in truth["plants"]]
    tag = f"{repo}-planted@{fx.sha}"
    res_file = RESULTS / f"planted-{repo}.json"
    # every default tool whose flags are cached for this copy: a run stopped part-way (Django under load) or a
    # later `run --tools code-intel-base code-intel-proto8` adds tools without losing the ones already scored
    tools_now = [t for t in DEFAULT_TOOLS if flags_cache(tag, t).exists()]
    if res_file.exists():
        result = json.loads(res_file.read_text())
        result["per_tool"] = current_names(result["per_tool"])
        tools_now += [t for t in result["per_tool"] if t not in tools_now]
    else:
        result = {
            "repo": repo,
            "sha": fx.sha,
            "n_plants": len(plants),
            "n_by_expected": dict(Counter(p.expected for p in plants)),
            "problems": truth.get("problems", []),
        }
    result["partial"] = sorted(set(DEFAULT_TOOLS) - set(tools_now))
    index = Index(inventory(copy))
    flags_by_tool = {}
    for tool in tools_now:
        if tool in rerun:
            flags_by_tool[tool] = run_tool(tool, copy, tag, index, cache=False)
        else:
            flags_by_tool[tool] = load_flags(flags_cache(tag, tool), tool)
    result["per_tool"] = score(plants, flags_by_tool)
    RESULTS.mkdir(parents=True, exist_ok=True)
    res_file.write_text(json.dumps(result, indent=1))
    return result


def report() -> str:
    from eval.dead.tools import current_names

    rows = [
        "| repo | tool | dead recall (confirmed) | dead recall (any tier) | controls flagged conf / any | "
        "test-only found / wrongly dead | unused import | unused export flagged |",
        "|---|---|---|---|---|---|---|---|",
    ]
    shape_rows = []
    for path in sorted(RESULTS.glob("planted-*.json")):
        r = json.loads(path.read_text())
        for tool, t in current_names(r["per_tool"]).items():
            c = t["controls"]
            to = t["test_only"]
            rows.append(
                f"| {r['repo']} | {tool} | {t['found_confirmed']}/{t['n_dead']} = {t['recall_confirmed']} | "
                f"{t['found_any']}/{t['n_dead']} = {t['recall_any']} | "
                f"{c['flagged_confirmed']}/{c['n']} / {c['flagged_any']}/{c['n']} | "
                f"{to['found']}/{to['n']} / {to['wrongly_confirmed_dead']} | "
                f"{t['unused_import']['found']}/{t['unused_import']['n']} | "
                f"{t['unused_export']['flagged_confirmed']}/{t['unused_export']['n']} |"
            )
            shapes = " ".join(f"{s}={v['confirmed']}/{v['n']}" for s, v in sorted(t["per_shape"].items()) if s in DEAD_SHAPES)
            shape_rows.append(f"| {r['repo']} | {tool} | {shapes} |")
    shape_head = "\n\nPer shape (confirmed tier, dead shapes):\n\n| repo | tool | shapes |\n|---|---|---|\n"
    return "\n".join(rows) + shape_head + "\n".join(shape_rows)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--repo", required=True, choices=sorted(FIXTURES))
    r.add_argument("--tools", nargs="+", default=list(DEFAULT_TOOLS))
    sub.add_parser("report")
    rs = sub.add_parser("rescore", help="re-run vulture on the existing copy and re-score (no rebuild)")
    rs.add_argument("--repo", required=True, choices=sorted(FIXTURES))
    p = sub.add_parser("plant", help="plant only (no tools), for inspection")
    p.add_argument("--repo", required=True, choices=sorted(FIXTURES))
    args = ap.parse_args(argv)
    if args.cmd == "run":
        run(args.repo, tuple(args.tools))
        print(report())
    elif args.cmd == "rescore":
        rescore(args.repo)
        print(report())
    elif args.cmd == "plant":
        copy, plants, problems = plant(FIXTURES[args.repo])
        print(copy, len(plants), Counter(p.shape for p in plants))
        for pr in problems:
            print("problem:", pr)
    else:
        print(report())


if __name__ == "__main__":
    sys.exit(main())
