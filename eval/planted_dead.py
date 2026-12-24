"""Planted-dead control: is truly dead code still caught, and does nothing live flip?

Copies a subject checkout into a scratch git repo and builds it. It then plants about 20 symbols that
are genuinely dead, builds again and checks two things:

  * planted recall: each planted symbol must come out ``dead`` or ``suspected`` (``alive`` is a miss);
  * flips: no symbol of the original code may change its dead-code status.

The planted shapes cover:
  * a private module function, a constant, and a two-function dead chain;
  * a dead private class with an instance method, a private method, a staticmethod and a classmethod;
  * a dead function behind a decorator (lru_cache);
  * a name-alike of a live private function, and a name-alike method of a live method;
  * a dead function that calls live code, and a dead function with a helper used only by it;
  * public names in a private module, and a script outside the package.
They are all dead even for a library (no public name in a public module). An application also gets a
public module function. Exit status 1 on a miss or a flip, so a gate can run it.

Usage (from the repo root):
    uv run python eval/planted_dead.py --src <checkout> [--keep <dir>] [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pipeline.dead_code import _is_library, _public_api_setting
from pipeline.scan import files_named

_GIT = ["git", "-c", "user.name=planted-dead", "-c", "user.email=planted-dead@localhost", "-c", "commit.gpgsign=false"]
_SKIP_DIRS = {"tests", "test", "docs", "doc", "examples", "example", "benchmarks", "scripts", "tools"}
SYMBOL_KINDS = ("Function", "Method", "Class", "Constant")


def _public_api_mode(repo: Path) -> bool:
    """Apply the root project's public API policy to the package chosen for planting."""
    setting = _public_api_setting(repo)
    return (
        setting if isinstance(setting, bool) else _is_library(repo, repo, [p.relative_to(repo) for p in files_named("__init__.py", repo)])
    )


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True)


def _copy_checkout(src: Path, dst: Path) -> None:
    """Tracked files of ``src`` (or the whole tree minus .git) into a fresh git repo at ``dst``."""
    try:
        listed = subprocess.run(["git", "ls-files", "-z"], cwd=src, check=True, capture_output=True, text=True).stdout
        files = [f for f in listed.split("\0") if f]
    except (subprocess.CalledProcessError, FileNotFoundError):
        files = [str(p.relative_to(src)) for p in src.rglob("*") if p.is_file() and ".git" not in p.parts]
    for rel in files:
        s = src / rel
        if s.is_file() and not s.is_symlink():
            (dst / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(s, dst / rel)
    _run(["git", "init", "-q"], dst)
    _run(["git", "add", "-A"], dst)
    _run([*_GIT, "commit", "-q", "-m", "subject copy"], dst)


def _build(repo: Path, db: Path) -> dict[str, tuple[str, str, str]]:
    """Build ``repo``; return symbol id -> (dead_status, kind, name)."""
    exe = Path(sys.executable).parent / "code-intel"
    cmd = [str(exe)] if exe.exists() else [sys.executable, "-m", "code_intel.cli"]
    subprocess.run([*cmd, "build", "--repo", str(repo), "--db", str(db)], check=True, capture_output=True, text=True)
    from code_intel.db import KuzuAdapter

    graph = KuzuAdapter(db)
    graph.init_db(read_only=True)
    try:
        rows = graph.query(
            "MATCH (n:CodeNode) WHERE n.kind IN ['Function', 'Method', 'Class', 'Constant'] RETURN n.id, n.kind, n.name, n.metadata"
        )
    finally:
        graph.close()
    return {nid: ((json.loads(meta) if meta else {}).get("dead_status", ""), kind, name) for nid, kind, name, meta in rows}


def _package_dir(repo: Path) -> Path:
    """The largest Python package at the root or under src/ (by .py file count)."""
    cands = []
    for base in (repo, repo / "src", repo / "lib"):
        if not base.is_dir():
            continue
        for d in sorted(base.iterdir()):
            if d.is_dir() and (d / "__init__.py").is_file() and d.name not in _SKIP_DIRS and not d.name.startswith("."):
                cands.append((len(list(d.rglob("*.py"))), d))
    if not cands:
        raise SystemExit(f"no Python package found in {repo}")
    return max(cands, key=lambda c: (c[0], str(c[1])))[1]


def _append(path: Path, text: str) -> None:
    body = path.read_text(encoding="utf-8") if path.exists() else ""
    if body and not body.endswith("\n"):
        body += "\n"
    path.write_text(body + "\n\n" + text.strip("\n") + "\n", encoding="utf-8")


def plant(repo: Path, before: dict[str, tuple[str, str, str]]) -> list[tuple[str, str]]:
    """Write the planted code into ``repo``; return [(symbol id, shape)]."""
    pkg = _package_dir(repo)

    def rel(p: Path) -> str:
        return p.relative_to(repo).as_posix()

    public_mods = sorted(p for p in pkg.glob("*.py") if not p.stem.startswith("_"))
    if len(public_mods) < 2:
        raise SystemExit(f"need two public modules in {rel(pkg)}")
    mod_a = public_mods[0]
    # B: a public module with a live top-level public function (for the "dead caller of live code" shape)
    live_fn: dict[str, str] = {}
    for nid, (status, kind, name) in before.items():
        if kind == "Function" and status == "alive" and not name.startswith("_") and nid.count(":") == 2:
            live_fn.setdefault(nid.split(":", 1)[0], name)
    mod_b = next((p for p in public_mods[1:] if rel(p) in live_fn), public_mods[1])
    private_mods = sorted(p for p in pkg.glob("_*.py") if p.stem not in ("__init__", "__main__"))
    mod_p = private_mods[0] if private_mods else pkg / "_planted_private.py"

    planted: list[tuple[str, str]] = []

    def sym(path: Path, qual: str, kind: str, shape: str) -> None:
        planted.append((f"{rel(path)}:{qual}:{kind}", shape))

    _append(
        mod_a,
        """
import functools as _planted_functools

_PLANTED_LIMIT = 7


def _planted_unused_total(order):
    return order * _PLANTED_LIMIT


def _planted_chain_head(rows):
    return _planted_chain_tail(rows) + 1


def _planted_chain_tail(rows):
    return len(rows)


@_planted_functools.lru_cache(maxsize=None)
def _planted_cached_rate(code):
    return len(code) * 0.5


class _PlantedLedger:
    def __init__(self, rows):
        self.rows = rows

    def total(self):
        return sum(self.rows)

    def _refresh(self):
        self.rows = list(self.rows)

    @staticmethod
    def parse_line(text):
        return text.split(",")

    @classmethod
    def from_rows(cls, rows):
        return cls(rows)
""",
    )
    sym(mod_a, "_PLANTED_LIMIT", "Constant", "private constant")
    sym(mod_a, "_planted_unused_total", "Function", "private module function (reads a dead constant)")
    sym(mod_a, "_planted_chain_head", "Function", "dead chain head")
    sym(mod_a, "_planted_chain_tail", "Function", "called only by a dead function")
    sym(mod_a, "_planted_cached_rate", "Function", "decorated (lru_cache)")
    sym(mod_a, "_PlantedLedger", "Class", "dead private class")
    sym(mod_a, "_PlantedLedger.total", "Method", "method of a dead class")
    sym(mod_a, "_PlantedLedger._refresh", "Method", "private method")
    sym(mod_a, "_PlantedLedger.parse_line", "Method", "staticmethod")
    sym(mod_a, "_PlantedLedger.from_rows", "Method", "classmethod")

    if not _public_api_mode(repo):
        _append(mod_a, "def planted_unused_report(rows):\n    return [r for r in rows if r]\n")
        sym(mod_a, "planted_unused_report", "Function", "public module function (application)")

    # Name-alikes: a live private function's name, defined again elsewhere; a live method's name on a dead class
    b_rel = rel(mod_b)
    b_text = mod_b.read_text(encoding="utf-8")
    alike_fn = sorted(
        name
        for nid, (status, kind, name) in before.items()
        if kind == "Function"
        and status == "alive"
        and name.startswith("_")
        and not name.startswith("__")
        and not nid.startswith(b_rel + ":")
        and name not in b_text
    )
    alike_m = sorted(
        name
        for nid, (status, kind, name) in before.items()
        if kind == "Method" and status == "alive" and not name.startswith("_") and len(name) > 3
    )
    text_b = ""
    if alike_fn:
        text_b += f"def {alike_fn[0]}(*args):\n    return None\n\n\n"
        sym(mod_b, alike_fn[0], "Function", "name-alike of a live private function")
    method_name = alike_m[0] if alike_m else "render"
    text_b += f"class _PlantedEchoBox:\n    def {method_name}(self):\n        return self\n\n\n"
    sym(mod_b, "_PlantedEchoBox", "Class", "dead class")
    sym(mod_b, f"_PlantedEchoBox.{method_name}", "Method", "name-alike of a live method")
    if b_rel in live_fn:
        text_b += f"def _planted_calls_live():\n    return {live_fn[b_rel]}\n\n\n"
        sym(mod_b, "_planted_calls_live", "Function", "dead function that reads live code")
    text_b += (
        "def _planted_report(rows):\n    return [_planted_format_row(r) for r in rows]\n\n\n"
        "def _planted_format_row(row):\n    return str(row)\n"
    )
    sym(mod_b, "_planted_report", "Function", "dead function with a private helper")
    sym(mod_b, "_planted_format_row", "Function", "private helper used only by dead code")
    _append(mod_b, text_b)

    _append(
        mod_p,
        """
def planted_private_module_helper(value):
    return value


class PlantedPrivateCache:
    def lookup_planted(self, key):
        return key
""",
    )
    sym(mod_p, "planted_private_module_helper", "Function", "public name in a private module")
    sym(mod_p, "PlantedPrivateCache", "Class", "public class in a private module")
    sym(mod_p, "PlantedPrivateCache.lookup_planted", "Method", "method of a dead class in a private module")

    script = repo / "scripts" / "planted_maintenance.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    _append(
        script,
        """
def rebuild_planted_index(paths):
    return sorted(paths)


class PlantedTool:
    def run_planted(self):
        return 0
""",
    )
    sym(script, "rebuild_planted_index", "Function", "public function in a script outside the package")
    sym(script, "PlantedTool", "Class", "class in a script")
    sym(script, "PlantedTool.run_planted", "Method", "method in a script")
    return planted


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--src", required=True, help="subject checkout (read only; it is copied)")
    ap.add_argument("--keep", help="keep the scratch copy and graphs in this directory")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    src = Path(args.src).resolve()
    os.environ.setdefault("GIT_CONFIG_NOSYSTEM", "1")

    work = Path(args.keep) if args.keep else Path(tempfile.mkdtemp(prefix="planted-dead-"))
    try:
        if work.exists() and args.keep:
            shutil.rmtree(work)
        repo = work / "repo"
        repo.mkdir(parents=True)
        _copy_checkout(src, repo)
        before = _build(repo, work / "before.db")
        planted = plant(repo, before)
        _run(["git", "add", "-A"], repo)
        after = _build(repo, work / "after.db")
    finally:
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)

    rows = []
    for nid, shape in planted:
        status = after.get(nid, ("missing",))[0]
        rows.append({"symbol": nid, "shape": shape, "status": status, "caught": status in ("dead", "suspected")})
    flips = sorted((nid, b[0], after[nid][0]) for nid, b in before.items() if nid in after and after[nid][0] != b[0])
    caught = sum(r["caught"] for r in rows)
    confirmed = sum(r["status"] == "dead" for r in rows)
    report = {
        "src": str(src),
        "library_mode": _public_api_mode(src),
        "planted": len(rows),
        "caught": caught,
        "confirmed_dead": confirmed,
        "recall": round(caught / len(rows), 3) if rows else None,
        "original_symbols": len(before),
        "flips": [list(f) for f in flips],
        "rows": rows,
    }
    if args.json:
        print(json.dumps(report, indent=1))
    else:
        print(f"planted-dead control: {src} (library mode: {report['library_mode']})")
        for r in rows:
            print(f"  {'ok  ' if r['caught'] else 'MISS'} {r['status']:9s} {r['symbol']}  [{r['shape']}]")
        print(
            f"  planted recall {caught}/{len(rows)} = {report['recall']} (confirmed dead {confirmed}, "
            f"suspected {caught - confirmed}); original symbols {len(before)}, status flips {len(flips)}"
        )
        for nid, b, a in flips[:20]:
            print(f"  FLIP {nid}: {b} -> {a}")
    return 0 if caught == len(rows) and not flips else 1


if __name__ == "__main__":
    sys.exit(main())
