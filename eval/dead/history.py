"""Git-history oracle (real recall): dead code that real maintainers removed, and whether each tool saw it first.

Why this oracle: planted dead code measures recall on shapes we chose; it cannot tell us whether the tool finds the
dead code that actually accumulates in real projects. A commit that deletes a symbol whose callers were already gone
at its parent is ground truth written by the repo's own maintainers, and it does not depend on any tool's call graph
(non-circular). Each case is graded at the PARENT commit, where the dead code still existed.

Pipeline:
  mine      candidate commits (message says remove/unused/dead/..., not deprecat/revert/merge) -> symbols present at
            the parent P and absent at the commit C (a symbol newly defined anywhere in C's diff is a move, not a
            removal) -> STRICT reference check at P: ``git grep -w name P`` over every tracked file, ignoring only the
            symbol's own span, comment-only hits and changelog files. Any other hit (code, string, docs) drops the
            case. One relaxation, recorded per case as ``chain``: a hit inside another symbol removed by the same
            commit that itself passes the strict check (a dead caller of a dead callee: transitive death at P).
  confirm   at P in a worktree: delete the symbol's lines, compile, and import its module with the fixture's venv;
            the import must not newly fail (a module that does not import at P on Python 3.12 is kept and marked
            ``import_unavailable``).
  curate    package code only (no tests/docs/examples), no dunders, no test_*; for libraries no PUBLIC API unless the
            commit message says unused/dead/internal (public = the eval/labels/README.md definition: no ``_`` in the
            qualname parts nor in a path component under the package); <= 4 cases per commit; prefer parents holding
            several cases (one build serves them).
  evaluate  for each (repo, parent): every tool on a worktree at P (eval.dead.tools.run_tool); found = the case's
            inventory key is flagged in tier ``confirmed`` (also reported: confirmed or possibly).

Usage (from the code-intel repo root):
    PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.history mine --repo click
    PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.history curate
    PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.history evaluate [--repo click] [--tools ...]
    PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.history report
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from eval.dead.fixtures import FIXTURES, HOME, WORK, git_env
from eval.dead.symbols import Symbol, _Collector, _module_level

DATA = Path(__file__).resolve().parent / "data"
CASES_FILE = DATA / "history_cases.jsonl"
HIST = WORK / "history"
COPIES = WORK / "copies"
RESULTS = WORK / "results"

MSG_RE = re.compile(r"\b(remov\w*|delet\w*|unused|dead|drop\w*|clean\w*[- ]?up|obsolete|unnecessary|no longer used)\b", re.IGNORECASE)
SKIP_RE = re.compile(r"deprecat|revert|merge", re.IGNORECASE)
# Django has ~3.4k "Removed ..." commits, most of them API removals after a deprecation cycle; its maintainers write
# "Removed unused X" for dead code, so mine Django on the narrower vocabulary (keeps the mining cheap and on target).
NARROW_RE = re.compile(r"\b(unused|dead|no longer used|obsolete|unnecessary|redundant)\b", re.IGNORECASE)
# the message words that let a public library symbol in: the maintainers say it was never part of a used API
INTERNAL_RE = re.compile(r"\b(unused|dead|internal|private|no longer used|obsolete|unnecessary|redundant)\b", re.IGNORECASE)
CHANGELOG_RE = re.compile(r"(^|/)(CHANGES|CHANGELOG|HISTORY|NEWS)[^/]*$", re.IGNORECASE)
KINDS = ("function", "method", "class", "constant")
PACKAGES = {"click": "click", "rich": "rich", "flask": "flask", "django": "django"}
BRANCH = "origin/main"
MAX_PER_COMMIT = 4


def git(repo: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, env=git_env(), errors="replace", check=False)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr[-500:]}")
    return proc.stdout


def symbols_of_text(file: str, text: str) -> list[Symbol]:
    """symbols.inventory_file on a blob's text (same keys as the live inventory)."""
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # old trees: invalid escape sequences etc.
        try:
            tree = ast.parse(text, filename=file)
        except (SyntaxError, ValueError):
            return []
    c = _Collector(file, text)
    c.visit(tree)
    return c.out + _module_level(tree, file)


@dataclass
class Commit:
    sha: str
    parent: str
    date: str
    subject: str
    body: str


_REMOVED_DEF_RE = re.compile(r"^-\s*(async\s+def|def|class)\s+\w+|^-[A-Z][A-Z0-9_]+\s*[:=]")


def commits_removing_defs(repo: Path) -> set[str]:
    """Commits whose diff removes a ``def``/``class`` line or a module constant (a cheap pre-filter: one git call)."""
    out = subprocess.run(
        ["git", "log", BRANCH, "--no-merges", "--format=@@C %H", "-U0", "--", "*.py"],
        cwd=repo,
        capture_output=True,
        env=git_env(),
        check=False,
    ).stdout.decode("utf-8", errors="replace")
    shas: set[str] = set()
    cur = None
    for line in out.splitlines():
        if line.startswith("@@C "):
            cur = line[4:].strip()
        elif cur and cur not in shas and line.startswith("-") and not line.startswith("---") and _REMOVED_DEF_RE.match(line):
            shas.add(cur)
    return shas


def candidate_commits(repo: Path, narrow: bool, all_commits: bool = False) -> list[Commit]:
    """Commits to mine. Default: the message says remove/unused/dead/...; ``all_commits``: any commit whose diff
    removes a definition (the strict reference check at the parent, not the message, is what makes a case dead;
    the message match is kept per case as ``msg_match``, the stronger evidence of intent)."""
    keep = commits_removing_defs(repo) if all_commits else None
    out = git(repo, "log", BRANCH, "--no-merges", "--format=%H%x1f%P%x1f%ad%x1f%s%x1f%b%x1e", "--date=short", "--", "*.py")
    commits = []
    for rec in out.split("\x1e"):
        rec = rec.strip("\n")
        if not rec:
            continue
        sha, parents, date, subject, body = (rec.split("\x1f") + [""] * 5)[:5]
        parents_l = parents.split()
        if len(parents_l) != 1:
            continue
        msg = subject + "\n" + body
        if SKIP_RE.search(subject):
            continue
        if keep is not None:
            if sha not in keep:
                continue
        elif not MSG_RE.search(msg) or (narrow and not NARROW_RE.search(msg)):
            continue
        commits.append(Commit(sha, parents_l[0], date, subject, body))
    return commits


def package_root(repo: Path, rev: str, pkg: str) -> str | None:
    for root in (f"src/{pkg}", pkg):
        proc = subprocess.run(
            ["git", "cat-file", "-e", f"{rev}:{root}/__init__.py"], cwd=repo, env=git_env(), capture_output=True, check=False
        )
        if proc.returncode == 0:
            return root
    return None


def changed_py_files(repo: Path, c: Commit) -> list[tuple[str, str]]:
    """(status, path) of .py files the commit changes (renames as delete + add)."""
    out = git(repo, "diff", "--name-status", "--no-renames", c.parent, c.sha, "--", "*.py")
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            rows.append((parts[0][0], parts[-1]))
    return rows


def blob(repo: Path, rev: str, path: str) -> str | None:
    proc = subprocess.run(["git", "show", f"{rev}:{path}"], cwd=repo, capture_output=True, env=git_env(), check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", errors="replace")


def is_public(sym: Symbol, root: str) -> bool:
    if any(p.startswith("_") for p in sym.qualname.split(".")):
        return False
    rel = sym.file[len(root) + 1 :] if sym.file.startswith(root + "/") else sym.file
    parts = rel.split("/")
    stem = parts[-1].removesuffix(".py")
    if any(p.startswith("_") for p in parts[:-1]):
        return False
    return not (stem.startswith("_") and stem not in ("__init__", "__main__"))


def _strip_comment(text: str) -> str:
    """The code part of a source line (a '#' outside quotes starts a comment); approximate but conservative."""
    quote = None
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#":
            return text[:i]
    return text


def grep_hits(repo: Path, rev: str, name: str) -> list[tuple[str, int, str]]:
    out = git(repo, "grep", "-n", "-w", "-I", "-e", name, rev, "--", ".", check=False)
    hits = []
    prefix = rev + ":"
    for line in out.splitlines():
        if not line.startswith(prefix):
            continue
        rest = line[len(prefix) :]
        try:
            path, ln, text = rest.split(":", 2)
            hits.append((path, int(ln), text))
        except ValueError:
            continue
    return hits


def classify_hits(hits: list[tuple[str, int, str]], sym: Symbol, name: str) -> dict[str, list[str]]:
    word = re.compile(rf"\b{re.escape(name)}\b")
    defline = re.compile(rf"\s*(async\s+def|def|class)\s+{re.escape(name)}\b")
    classes: dict[str, list[str]] = defaultdict(list)
    for path, ln, text in hits:
        if path == sym.file and sym.start <= ln <= sym.end:
            continue
        if CHANGELOG_RE.search(path):
            continue
        if path.endswith(".py") and not word.search(_strip_comment(text)):
            continue  # only in a comment
        if path.endswith(".py") and defline.match(text):
            continue  # another symbol's own ``def name``/``class name`` line is a definition, not a use
        kind = "py" if path.endswith(".py") else ("docs" if re.search(r"\.(rst|md|txt)$", path) else "other")
        classes[kind].append(f"{path}:{ln}")
    return dict(classes)


# names a framework or the stdlib dispatches by a computed string (getattr(self, "visit_" + kind)): a strict grep
# cannot see those uses, so a removed one may have been alive; leave them out of the case set
_DISPATCH_PREFIXES = ("visit_", "do_", "handle_", "_repr_", "_ipython_", "pytest_", "setUp", "tearDown", "test")


def mine_repo(name: str, limit: int | None = None, all_commits: bool = False) -> list[dict]:
    fx = FIXTURES[name]
    repo = fx.checkout
    pkg = PACKAGES[name]
    narrow = name == "django"
    commits = candidate_commits(repo, narrow, all_commits)
    if limit:
        commits = commits[:limit]
    rows: list[dict] = []
    t0 = time.monotonic()
    for i, c in enumerate(commits):
        files = changed_py_files(repo, c)
        if not any(st in "MD" for st, _ in files):
            continue
        root = package_root(repo, c.parent, pkg)
        if root is None:
            continue
        before: dict[str, Symbol] = {}
        after_names: set[str] = set()
        before_names: set[str] = set()
        for st, path in files:
            if st in "MD":
                text = blob(repo, c.parent, path)
                if text is not None:
                    for s in symbols_of_text(path, text):
                        before[s.key] = s
                        before_names.add(s.name)
        after_keys: set[str] = set()
        added_names: set[str] = set()  # names newly defined by the commit anywhere: removing one is a move/rename
        prev_names_by_file: dict[str, set[str]] = defaultdict(set)
        for s in before.values():
            prev_names_by_file[s.file].add(s.name)
        for st, path in files:
            if st in "MA":
                text = blob(repo, c.sha, path)
                for s in symbols_of_text(path, text or ""):
                    after_keys.add(s.key)
                    after_names.add(s.name)
                    if s.name not in prev_names_by_file.get(path, set()):
                        added_names.add(s.name)
        removed = [s for k, s in before.items() if k not in after_keys and s.kind in KINDS]
        removed_keys = {s.key for s in removed}
        # report only the outermost removed symbol (a removed class's methods go with it)
        outer = []
        for s in removed:
            if s.parent_class and f"{s.file}::{s.parent_class}" in removed_keys:
                continue
            outer.append(s)
        for s in outer:
            row = {
                "repo": name,
                "commit": c.sha,
                "parent": c.parent,
                "date": c.date,
                "message": c.subject,
                "internal_msg": bool(INTERNAL_RE.search(c.subject + "\n" + c.body)),
                "msg_match": bool(MSG_RE.search(c.subject + "\n" + c.body)),
                "file": s.file,
                "qualname": s.qualname,
                "kind": s.kind,
                "name": s.name,
                "line_at_parent": s.line,
                "start": s.start,
                "end": s.end,
                "package_root": root,
                "excluded": None,
            }
            rel = s.file[len(root) + 1 :] if s.file.startswith(root + "/") else None
            if rel is None:
                row["excluded"] = "outside_package"
            elif s.name.startswith("__") and s.name.endswith("__"):
                row["excluded"] = "dunder"
            elif s.name.startswith("test") or "/tests/" in s.file or "/testing/" in s.file:
                row["excluded"] = "test"
            elif s.name.startswith(_DISPATCH_PREFIXES):
                row["excluded"] = "dispatch_by_name"
            elif s.name in added_names:
                row["excluded"] = "moved_or_renamed"
            elif fx.kind == "library" and is_public(s, root) and not row["internal_msg"]:
                row["excluded"] = "public_api_removal"
            if row["excluded"] is None:
                row["hits"] = classify_hits(grep_hits(repo, c.parent, s.name), s, s.name)
            rows.append(row)
        if (i + 1) % 50 == 0:
            print(f"  {name}: {i + 1}/{len(commits)} commits, {len(rows)} removed symbols, {time.monotonic() - t0:.0f}s", file=sys.stderr)
    # chain relaxation: hits inside another strict-clean symbol removed by the same commit do not count
    by_commit: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_commit[r["commit"]].append(r)
    for rs in by_commit.values():
        changed = True
        while changed:
            changed = False
            clean = [r for r in rs if r["excluded"] is None and not r["hits"]]
            for r in rs:
                if r["excluded"] is not None or not r["hits"] or r.get("chain"):
                    continue
                py = r["hits"].get("py", [])
                if set(r["hits"]) - {"py"}:
                    continue

                def inside(h: str, r: dict = r, clean: list[dict] = clean) -> bool:
                    path, ln = h.rsplit(":", 1)
                    return any(o is not r and o["file"] == path and o["start"] <= int(ln) <= o["end"] for o in clean)

                if py and all(inside(h) for h in py):
                    r["chain"] = sorted(
                        {
                            o["qualname"]
                            for o in clean
                            for h in py
                            if o["file"] == h.rsplit(":", 1)[0] and o["start"] <= int(h.rsplit(":", 1)[1]) <= o["end"]
                        }
                    )
                    r["hits"] = {}
                    changed = True
    HIST.mkdir(parents=True, exist_ok=True)
    out = HIST / f"{name}-mined{'-all' if all_commits else ''}.jsonl"
    out.write_text("".join(json.dumps(r) + "\n" for r in rows))
    kept = [r for r in rows if r["excluded"] is None and not r["hits"]]
    print(
        f"{name}: {len(commits)} candidate commits, {len(rows)} removed symbols, {len(kept)} strict-dead at parent "
        f"({Counter(r['excluded'] or ('hits' if r.get('hits') else 'kept') for r in rows)}) "
        f"in {time.monotonic() - t0:.0f}s -> {out}",
        file=sys.stderr,
    )
    return rows


# ---------------------------------------------------------------- confirm at the parent


def worktree(name: str, rev: str) -> Path:
    fx = FIXTURES[name]
    path = COPIES / f"{name}-hist-{rev[:8]}"
    if not (path / ".git").exists():
        COPIES.mkdir(parents=True, exist_ok=True)
        git(fx.checkout, "worktree", "add", "--detach", "--force", str(path), rev)
    else:
        head = git(path, "rev-parse", "HEAD").strip()
        if not head.startswith(rev[:8]):
            git(path, "checkout", "-q", "--detach", "--force", rev)
    return path


def _module_of(file: str, root_dir: str) -> str:
    rel = file[len(root_dir) + 1 :] if root_dir not in ("", ".") else file
    mod = rel[:-3].replace("/", ".")
    return mod.removesuffix(".__init__")


_IMPORT_SNIPPET = r"""
import importlib, sys, traceback
mod = sys.argv[1]
if mod.split('.')[0] == 'django':
    try:
        import django
        from django.conf import settings
        settings.configure(INSTALLED_APPS=['django.contrib.contenttypes', 'django.contrib.auth',
                                           'django.contrib.sessions', 'django.contrib.admin',
                                           'django.contrib.messages'],
                           DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}})
        django.setup()
    except Exception:
        pass
try:
    importlib.import_module(mod)
except BaseException:
    traceback.print_exc()
    sys.exit(1)
"""


_SITE_RE = re.compile(r"/[^\s'\"()]*?/site-packages/")
_ABS_RE = re.compile(r"(?<![\w<])/(?:Users|home|private|tmp|var|opt)/[^\s'\"()]*")


def scrub(text: str) -> str:
    """Error text fit for a committed file: no absolute local paths, user or machine names.

    Why: the case set is tracked in a public repo, and a traceback names the venv and checkout it ran in (a
    werkzeug ImportError carried the user's home directory into history_cases.jsonl). Site-packages paths become
    <venv>/, the eval root becomes <home>/, and any other absolute path is replaced whole by <path>."""
    text = _SITE_RE.sub("<venv>/", text)  # first: a venv lives under the eval root
    text = text.replace(str(HOME), "<home>").replace("<home><venv>/", "<venv>/")
    return _ABS_RE.sub("<path>", text)


def _import_ok(name: str, copy: Path, module: str, py_root: str) -> tuple[bool, str]:
    fx = FIXTURES[name]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(copy / py_root) if py_root not in ("", ".") else str(copy)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        proc = subprocess.run(
            [str(fx.python), "-c", _IMPORT_SNIPPET, module], cwd=copy, capture_output=True, text=True, env=env, timeout=120, check=False
        )
    except subprocess.TimeoutExpired:
        return False, "timeout"
    return proc.returncode == 0, scrub(proc.stderr.strip().splitlines()[-1]) if proc.stderr.strip() else ""


def _delete_lines(text: str, start: int, end: int) -> list[str]:
    """Variants of *text* with lines start..end removed: plain, then with a ``pass`` (an emptied block)."""
    lines = text.splitlines(keepends=True)
    first = lines[start - 1]
    indent = first[: len(first) - len(first.lstrip())]
    plain = lines[: start - 1] + lines[end:]
    padded = [*lines[: start - 1], indent + "pass\n", *lines[end:]]
    return ["".join(plain), "".join(padded)]


def confirm_case(row: dict) -> dict:
    name = row["repo"]
    copy = worktree(name, row["parent"])
    path = copy / row["file"]
    original = path.read_text(encoding="utf-8", errors="replace")
    py_root = "src" if row["package_root"].startswith("src/") else "."
    module = _module_of(row["file"], "src" if py_root == "src" else "")
    checks: dict[str, object] = {"module": module}
    base_ok, base_err = _import_ok(name, copy, module, py_root)
    checks["import_at_parent"] = base_ok
    compiled = None
    for variant in _delete_lines(original, row["start"], row["end"]):
        try:
            compile(variant, row["file"], "exec")
            compiled = variant
            break
        except SyntaxError:
            continue
    checks["compile"] = compiled is not None
    if compiled is not None and base_ok:
        try:
            path.write_text(compiled, encoding="utf-8")
            ok, err = _import_ok(name, copy, module, py_root)
        finally:
            path.write_text(original, encoding="utf-8")
        checks["import_after_delete"] = ok
        if not ok:
            checks["import_error"] = err[-300:]
    elif not base_ok:
        checks["import_unavailable"] = base_err[-300:]
    checks["pass"] = bool(checks["compile"]) and checks.get("import_after_delete", True) is not False
    return checks


# ---------------------------------------------------------------- curate

_NO_OVERRIDE_BASES = frozenset({"object", "Protocol", "Generic", "NamedTuple", "TypedDict", "ABC"})


def external_bases(row: dict) -> list[str]:
    """Bases of a removed method's class that the repo does not define at the parent.

    Why: a strict grep cannot see a call made by a base class that lives outside the repo. Django's
    ``HTMLParser.parse_starttag`` override (removed in 2c125bde as an "obsolete workaround") had no in-repo
    reference, yet the stdlib ``html.parser`` called it, so it was alive at the parent. Such methods leave the case set.
    """
    if row["kind"] != "method":
        return []
    repo = FIXTURES[row["repo"]].checkout
    text = blob(repo, row["parent"], row["file"]) or ""
    owner = row["qualname"].rsplit(".", 1)[0]
    # every class statement of that name (conditional definitions: ``if PY3: class X(A) else: class X(B)``); a
    # module-level ``X = ...`` of the same name is not a class and must not shadow it
    classes = [s for s in symbols_of_text(row["file"], text) if s.kind == "class" and s.qualname == owner]
    out = []
    for base, cls in ((b, c) for c in classes for b in c.bases):
        name = base.split("[", 1)[0].rsplit(".", 1)[-1].strip()
        if not name.isidentifier() or name in _NO_OVERRIDE_BASES:
            continue
        if name == cls.name:  # ``class HTMLParser(html.parser.HTMLParser)``: the base is the external namesake
            out.append(name)
            continue
        # POSIX ERE (git grep -E): no \b or \s
        found = git(repo, "grep", "-l", "-E", rf"^[[:space:]]*class {name}([^A-Za-z0-9_]|$)", row["parent"], "--", "*.py", check=False)
        if not found.strip():
            out.append(name)
    return out


def curate(repos: list[str], per_repo_cap: int = 14) -> list[dict]:
    """Pick the case set from the mined rows: strict-clean, confirmed at the parent, <= 4 per commit.

    Parents holding several cases come first (one build of a parent serves all of its cases), then the rest by
    date, spread across the history (newest first within a repo, so the trees stay close to what the tools target)."""
    cases: list[dict] = []
    for name in repos:
        rows: dict[tuple[str, str], dict] = {}
        for suffix in ("-all", ""):  # message-mined rows win over the all-commits rows for the same symbol
            mined = HIST / f"{name}-mined{suffix}.jsonl"
            if mined.exists():
                for line in mined.read_text().splitlines():
                    r = json.loads(line)
                    r.setdefault("msg_match", suffix == "")
                    rows[(r["commit"], f"{r['file']}::{r['qualname']}")] = r
        clean = [r for r in rows.values() if r["excluded"] is None and not r.get("hits") and not r["name"].startswith(_DISPATCH_PREFIXES)]
        by_commit: dict[str, list[dict]] = defaultdict(list)
        for r in clean:
            by_commit[r["commit"]].append(r)
        # message-matched commits first (the maintainers said the code was unused), then parents holding several
        # cases (one build serves them), newest first
        order = sorted(
            by_commit.values(),
            key=lambda rs: (
                not any(r["msg_match"] for r in rs),
                -min(len(rs), MAX_PER_COMMIT),
                "".join(chr(0x10FFFF - ord(ch)) for ch in rs[0]["date"]),
            ),
        )
        picked: list[dict] = []
        for rs in order:
            if len(picked) >= per_repo_cap:
                break
            # this sandbox refuses to create .gitmodules, so a parent tree that has one cannot be checked out as a
            # worktree (2026-12-16, flask 7126a223); such parents are skipped and counted, never forced
            if (
                subprocess.run(
                    ["git", "cat-file", "-e", f"{rs[0]['parent']}:.gitmodules"],
                    cwd=FIXTURES[name].checkout,
                    env=git_env(),
                    capture_output=True,
                    check=False,
                ).returncode
                == 0
            ):
                print(
                    f"  skip {name} parent {rs[0]['parent'][:8]}: tree has .gitmodules (worktree blocked by the "
                    f"sandbox); {len(rs)} case(s)",
                    file=sys.stderr,
                )
                continue
            rs = sorted(rs, key=lambda r: (r["file"], r["line_at_parent"]))
            took = 0
            for r in rs:
                if took >= MAX_PER_COMMIT or len(picked) >= per_repo_cap:
                    break
                ext = external_bases(r)
                if ext:
                    print(f"  skip {name} {r['commit'][:8]} {r['qualname']}: method on a class with external base {ext}", file=sys.stderr)
                    continue
                checks = confirm_case(r)
                r["checks"] = checks
                print(f"  confirm {name} {r['commit'][:8]} {r['file']}::{r['qualname']}: {checks}", file=sys.stderr)
                if not checks["pass"]:
                    continue
                picked.append(r)
                took += 1
        cases.extend(picked)
    keep = (
        "repo",
        "commit",
        "parent",
        "date",
        "message",
        "msg_match",
        "file",
        "qualname",
        "kind",
        "name",
        "line_at_parent",
        "start",
        "end",
        "chain",
        "checks",
    )
    cases = [{k: c.get(k) for k in keep} for c in cases]
    cases.sort(key=lambda c: (c["repo"], c["date"], c["commit"], c["file"], c["line_at_parent"]))
    DATA.mkdir(parents=True, exist_ok=True)
    existing = []
    if CASES_FILE.exists():
        existing = [json.loads(line) for line in CASES_FILE.read_text().splitlines() if line.strip()]
    merged = [c for c in existing if c["repo"] not in repos] + cases
    merged.sort(key=lambda c: (c["repo"], c["date"], c["commit"], c["file"], c["line_at_parent"]))
    tmp = CASES_FILE.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(c, sort_keys=True) + "\n" for c in merged))
    os.replace(tmp, CASES_FILE)
    print(f"curated {len(cases)} cases for {repos} -> {CASES_FILE} ({len(merged)} total)", file=sys.stderr)
    return merged


# ---------------------------------------------------------------- evaluate

EVAL_TOOLS = ("vulture-60", "vulture-100", "code-intel-main", "code-intel-base", "code-intel-proto8")


def rescrub_cases() -> int:
    """Rewrite history_cases.jsonl with every string value passed through scrub(); returns rows changed."""

    def walk(v: object) -> object:
        if isinstance(v, str):
            return scrub(v)
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        return v

    rows = load_cases()
    clean = [walk(r) for r in rows]
    tmp = CASES_FILE.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(c, sort_keys=True) + "\n" for c in clean))
    os.replace(tmp, CASES_FILE)
    return sum(a != b for a, b in zip(rows, clean))


def load_cases() -> list[dict]:
    return [json.loads(line) for line in CASES_FILE.read_text().splitlines() if line.strip()]


# One wait budget for the whole run, not per build: Django-scale builds run only at a 1-min load <= 20 (a shared
# machine), and at load ~22 a per-build 20-min wait would stall 12 builds for hours (2026-12-16).
_LOAD_BUDGET_S = [1200]


def _wait_for_load(limit: float = 20.0) -> bool:
    while os.getloadavg()[0] > limit:
        if _LOAD_BUDGET_S[0] <= 0:
            return False
        time.sleep(60)
        _LOAD_BUDGET_S[0] -= 60
    return True


def evaluate(
    repos: list[str] | None, tools: tuple[str, ...], max_django_parents: int = 4, scored_name: str = "history-cases-scored.jsonl"
) -> list[dict]:
    from eval.dead.symbols import Index, inventory
    from eval.dead.tools import current_names, run_tool

    cases = [c for c in load_cases() if repos is None or c["repo"] in repos]
    by_parent: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for c in cases:
        by_parent[(c["repo"], c["parent"])].append(c)
    # one scored file per concurrent run (report() merges them): two runs rewriting one file would drop each
    # other's rows
    scored_file = RESULTS / scored_name
    RESULTS.mkdir(parents=True, exist_ok=True)
    prior: dict[tuple[str, str, str], dict] = {}
    if scored_file.exists():
        for line in scored_file.read_text().splitlines():
            r = json.loads(line)
            r["per_tool"] = current_names(r["per_tool"])
            prior[(r["repo"], r["commit"], r["key"])] = r
    django_done = 0
    scored: list[dict] = []
    for (name, parent), cs in sorted(by_parent.items()):
        if name == "django":
            if django_done >= max_django_parents:
                for c in cs:
                    scored.append(_score_row(c, dict.fromkeys(tools, "skipped"), {}))
                continue
            django_done += 1
        copy = worktree(name, parent)
        index = Index(inventory(copy))
        tag = f"{name}-hist@{parent[:8]}"
        verdicts: dict[str, dict[str, str]] = {}
        status: dict[str, str] = {}
        for tool in tools:
            if tool.startswith("ci-") and name == "django" and not _wait_for_load():
                status[tool] = "skipped_load"
                continue
            t0 = time.monotonic()
            try:
                flags = run_tool(tool, copy, tag, index)
                status[tool] = "ok"
            except Exception as exc:  # noqa: BLE001 - an old tree a tool cannot build counts as not found, reported apart
                status[tool] = "build_failed"
                print(f"  {tag} {tool}: FAILED {str(exc)[:300]}", file=sys.stderr)
                continue
            verdicts[tool] = {f.key: f.tier for f in flags if f.key}
            print(f"  {tag} {tool}: {len(flags)} flags in {time.monotonic() - t0:.0f}s", file=sys.stderr)
        for c in cs:
            row = _score_row(c, status, verdicts)
            old_row = prior.get((row["repo"], row["commit"], row["key"]))
            if old_row:  # keep the other tools' verdicts from an earlier run
                row["per_tool"] = {**old_row["per_tool"], **row["per_tool"]}
            scored.append(row)
        # persist after each parent so a stop loses nothing
        done_keys = {(r["repo"], r["commit"], r["key"]) for r in scored}
        rest = [r for k, r in prior.items() if k not in done_keys]
        tmp = scored_file.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rest + scored))
        os.replace(tmp, scored_file)
    return scored


def _score_row(c: dict, status: dict[str, str], verdicts: dict[str, dict[str, str]]) -> dict:
    key = f"{c['file']}::{c['qualname']}"
    per_tool = {}
    for tool, st in status.items():
        tier = verdicts.get(tool, {}).get(key) if st == "ok" else None
        per_tool[tool] = {"status": st, "tier": tier}
    return {
        "repo": c["repo"],
        "commit": c["commit"],
        "parent": c["parent"],
        "key": key,
        "kind": c["kind"],
        "chain": bool(c.get("chain")),
        "per_tool": per_tool,
    }


def report(tools: tuple[str, ...] = (*EVAL_TOOLS, "code-intel-now", "code-intel")) -> str:
    from eval.dead.tools import current_names

    merged: dict[tuple[str, str, str], dict] = {}
    for scored_file in sorted(RESULTS.glob("history-cases-scored*.jsonl")):
        for line in scored_file.read_text().splitlines():
            if line.strip():
                r = json.loads(line)
                r["per_tool"] = current_names(r["per_tool"])
                k = (r["repo"], r["commit"], r["key"])
                if k in merged:
                    merged[k]["per_tool"].update(r["per_tool"])
                else:
                    merged[k] = r
    rows = list(merged.values())
    tools = tuple(t for t in tools if any(t in r["per_tool"] for r in rows))
    per_repo: dict[str, dict] = {}
    out_json: dict = {"per_repo": per_repo, "overall": {}}
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        groups[r["repo"]].append(r)
    groups_all = dict(groups)
    groups_all["ALL"] = rows

    def stats(rs: list[dict], tool: str) -> dict:
        evaluated = [r for r in rs if r["per_tool"].get(tool, {}).get("status") in ("ok", "build_failed")]
        conf = sum(r["per_tool"][tool]["tier"] == "confirmed" for r in evaluated)
        anyt = sum(r["per_tool"][tool]["tier"] in ("confirmed", "possibly") for r in evaluated)
        failed = sum(r["per_tool"][tool]["status"] == "build_failed" for r in evaluated)
        n = len(evaluated)
        return {
            "n": n,
            "found_confirmed": conf,
            "found_any": anyt,
            "build_failed": failed,
            "recall_confirmed": round(conf / n, 3) if n else None,
            "recall_any": round(anyt / n, 3) if n else None,
            "misses": [r["key"] + "@" + r["parent"][:8] for r in evaluated if r["per_tool"][tool]["tier"] != "confirmed"],
        }

    lines = ["| repo | n | " + " | ".join(tools) + " |", "|---|---|" + "---|" * len(tools)]
    for repo, rs in groups_all.items():
        tool_stats = {t: stats(rs, t) for t in tools}
        if repo == "ALL":
            out_json["overall"] = {"n_cases": len(rs), "per_tool": tool_stats}
        else:
            per_repo[repo] = {"n_cases": len(rs), "per_tool": tool_stats}
        cells = []
        for t in tools:
            s = tool_stats[t]
            if not s["n"]:
                cells.append("–")
                continue
            cell = f"{s['recall_confirmed']:.2f} / {s['recall_any']:.2f}"
            if s["build_failed"]:
                cell += f" ({s['build_failed']} build fail)"
            cells.append(cell)
        lines.append(f"| {repo} | {len(rs)} | " + " | ".join(cells) + " |")
    (RESULTS / "history.json").write_text(json.dumps(out_json, indent=1))
    table = "\n".join(lines)
    (RESULTS / "history.md").write_text("recall: confirmed tier / confirmed-or-possibly\n\n" + table + "\n")
    return table


def main() -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("mine")
    m.add_argument("--repo", action="append", required=True)
    m.add_argument("--limit", type=int)
    m.add_argument("--all-commits", action="store_true", help="every commit that removes a definition")
    c = sub.add_parser("curate")
    c.add_argument("--repo", action="append")
    c.add_argument("--cap", type=int, default=14)
    e = sub.add_parser("evaluate")
    e.add_argument("--repo", action="append")
    e.add_argument("--tools", nargs="+", default=list(EVAL_TOOLS))
    e.add_argument("--scored-file", default="history-cases-scored.jsonl")
    sub.add_parser("report")
    sub.add_parser("scrub", help="rewrite the case file with local paths removed from stored text")
    args = ap.parse_args()
    if args.cmd == "mine":
        for r in args.repo:
            mine_repo(r, args.limit, args.all_commits)
    elif args.cmd == "curate":
        for r in args.repo or list(PACKAGES):
            curate([r], args.cap)
    elif args.cmd == "evaluate":
        evaluate(args.repo, tuple(args.tools), scored_name=args.scored_file)
        print(report())
    elif args.cmd == "scrub":
        print(f"scrubbed {rescrub_cases()} rows in {CASES_FILE.name}")
    else:
        print(report())


if __name__ == "__main__":
    main()
