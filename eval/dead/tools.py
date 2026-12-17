"""Run each dead-code tool under test on a checkout and normalise its verdicts onto the symbol inventory.

Tools:
    code-intel          code-intel in this working tree (the change under test)
    code-intel-main     code-intel at main 81a8c9a  (frozen copy at $DEAD_EVAL_HOME/tools/main)
    code-intel-base     code-intel at base d5d1d2c  ($DEAD_EVAL_HOME/tools/base)
    code-intel-proto8   main 81a8c9a + the call-graph resolver prototypes (protos 1-8 + value references;
                        work/arms/proto8-fullstack.diff): "the call graph after the resolver work lands", which
                        separates how much of dead-code quality is call-graph recall and how much is classification
    code-intel-now      code-intel at the current main ($DEAD_EVAL_HOME/tools/main-now, a worktree moved to
                        origin/main): "main before this change" when main has moved since 81a8c9a; cached by its commit
    vulture-60 / vulture-100   vulture 2.x at --min-confidence 60 / 100
    skylos              Skylos at the release the groundtruth harness pins and installs (groundtruth.SKYLOS_VERSION)

The code-intel arms were named ci-lane, ci-main, ci-base, ci-proto8 and ci-now before 2026-12-16.

Every tool's output becomes ``Flag`` rows keyed by the stdlib-ast inventory (symbols.py), so the oracles compare
like with like. code-intel tiers: ``confirmed`` (dead_status "dead") and ``possibly`` ("suspected"); vulture and Skylos
have one tier, ``confirmed``. A flag whose symbol the inventory cannot place keeps ``key=None`` and is reported, not dropped.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from eval.dead.fixtures import HOME, ORACLE_PYTHON, WORK, background, git_env
from eval.dead.symbols import Index, Symbol, inventory

WORKING_TREE = Path(__file__).resolve().parents[2]
CODE_INTEL_TOOLS = {
    "code-intel-main": HOME / "tools" / "main",
    "code-intel-base": HOME / "tools" / "base",
    "code-intel-proto8": HOME / "tools" / "proto8",
    "code-intel-now": HOME / "tools" / "main-now",
    "code-intel": WORKING_TREE,
}
VULTURE_TOOLS = {"vulture-60": 60, "vulture-100": 100}
SKYLOS_TOOLS = ("skylos",)
ALL_TOOLS = (*CODE_INTEL_TOOLS, *VULTURE_TOOLS, *SKYLOS_TOOLS)
LEGACY_TOOLS = {  # the code-intel tools' names before 2026-12-16; results cached under them are still read
    "ci-lane": "code-intel",
    "ci-main": "code-intel-main",
    "ci-base": "code-intel-base",
    "ci-proto8": "code-intel-proto8",
    "ci-now": "code-intel-now",
}
_OLD_NAMES = {new: old for old, new in LEGACY_TOOLS.items()}
EXTRACT = Path(__file__).resolve().parent / "_ci_extract.py"

_ENV_CAPS = {
    "OMP_NUM_THREADS": "2",
    "MKL_NUM_THREADS": "2",
    "RAYON_NUM_THREADS": "2",
    "OPENBLAS_NUM_THREADS": "2",
    "GIT_CONFIG_GLOBAL": "/dev/null",
}


def tool_env() -> dict[str, str]:
    """The environment every tool under test runs in: threads capped at 2, and no inherited VIRTUAL_ENV, so uv uses
    each checkout's own environment."""
    env = dict(os.environ)
    env.update(_ENV_CAPS)
    env.pop("VIRTUAL_ENV", None)
    return env


@dataclass
class Flag:
    tool: str
    key: str | None
    file: str
    line: int
    name: str
    kind: str  # inventory kind when placed, else the tool's own kind
    tier: str  # confirmed | possibly
    reason: str
    detail: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------- code-intel


def checkout_command(checkout: Path, argv: list[str]) -> tuple[list[str], dict[str, str]]:
    """The command that runs *argv* (``code-intel ...`` or ``python ...``) with *checkout*'s code, and its environment.

    By default uv runs the checkout's own environment. ``$DEAD_EVAL_PYTHON`` names a shared interpreter instead, one
    that has the dependencies but not the project (a worker's environment per uv.lock); the checkout then comes first
    on PYTHONPATH, so several checkouts with the same lock file share one environment."""
    env = tool_env()
    shared = os.environ.get("DEAD_EVAL_PYTHON")
    if not shared:
        return ["uv", "run", "-q", "--project", str(checkout), "--python", "3.12", *argv], env
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(checkout), env.get("PYTHONPATH", "")) if p)
    entry = ["-m", "code_intel.cli"] if argv[0] == "code-intel" else []
    return [shared, *entry, *argv[1:]], env


def build_code_intel(tool: str, repo: Path, db: Path, log: Path | None = None, timeout: float | None = None) -> float:
    """Build a graph of *repo* with code-intel version *tool*; returns seconds. Raises on a failed build, and
    subprocess.TimeoutExpired after *timeout* seconds (None: no limit)."""
    checkout = CODE_INTEL_TOOLS[tool]
    db.parent.mkdir(parents=True, exist_ok=True)
    if db.exists():
        subprocess.run(["rm", "-rf", str(db)], check=True)
    for side in (Path(str(db) + ".wal"), Path(str(db) + ".lock")):
        side.unlink(missing_ok=True)
    t0 = time.monotonic()
    cmd, env = checkout_command(checkout, ["code-intel", "build", "--repo", str(repo), "--db", str(db)])
    proc = subprocess.run(background(cmd), cwd=checkout, capture_output=True, text=True, env=env, timeout=timeout)
    if log is not None:
        log.write_text(proc.stdout + "\n--- stderr ---\n" + proc.stderr)
    if proc.returncode != 0:
        raise RuntimeError(f"{tool} build of {repo} failed ({proc.returncode}): {proc.stderr[-2000:]}")
    return time.monotonic() - t0


def extract_code_intel(tool: str, db: Path) -> list[dict]:
    """The extractor's rows for graph *db*, run in *tool*'s own checkout, so each arm reads its graph with its own code."""
    checkout = CODE_INTEL_TOOLS[tool]
    cmd, env = checkout_command(checkout, ["python", str(EXTRACT), str(db)])
    proc = subprocess.run(cmd, cwd=checkout, capture_output=True, text=True, env=env, check=True)
    return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]


def code_intel_flags(tool: str, rows: list[dict], index: Index) -> list[Flag]:
    """The extractor's rows as flags in the oracles' key space."""
    out: list[Flag] = []
    for r in rows:
        tier = {"dead": "confirmed", "suspected": "possibly"}.get(r["status"])
        if tier is None:
            continue
        sym = index.get(r["file"], r["qualname"]) or index.at(r["file"], r["start"] or 0, r["name"])
        out.append(
            Flag(
                tool,
                sym.key if sym else None,
                r["file"],
                r["start"] or 0,
                r["name"],
                sym.kind if sym else r["kind"].lower(),
                tier,
                r["reason"],
                r["detail"],
            )
        )
    return out


# ---------------------------------------------------------------- vulture

_VULTURE_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+): (?P<msg>unused (?P<what>[a-z ]+?) '(?P<name>[^']+)'|"
    r"unreachable code[^(]*)(?: \((?P<conf>\d+)% confidence(?:, \d+ lines?)?\))?$"
)
_VULTURE_KIND = {
    "function": "function",
    "method": "method",
    "class": "class",
    "property": "method",
    "variable": "variable",
    "import": "import",
    "attribute": "attribute",
    "argument": "argument",
}


# vulture wraps a bare --exclude pattern as *pattern*, so "build" also skipped pipeline/build.py and Django's
# tests/distinct_on_fields/; anchored globs exclude only the directories meant.
VULTURE_EXCLUDE = ("*/.venv/*", ".venv/*", "build/*", "dist/*", "*/node_modules/*", "node_modules/*")


def run_vulture(repo: Path, min_conf: int, paths: tuple[str, ...] = (".",), exclude: tuple[str, ...] = VULTURE_EXCLUDE) -> list[dict]:
    """vulture's findings on *repo* at *min_conf*, parsed from its text output."""
    cmd = [str(ORACLE_PYTHON), "-m", "vulture", *paths, "--min-confidence", str(min_conf), "--exclude", ",".join(exclude)]
    proc = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, env=tool_env())
    if proc.returncode not in (0, 1, 3):  # 3 = dead code found
        raise RuntimeError(f"vulture failed ({proc.returncode}): {proc.stderr[-2000:]}")
    rows = []
    for line in proc.stdout.splitlines():
        m = _VULTURE_RE.match(line.strip())
        if not m:
            continue
        file = m["file"].removeprefix("./")
        rows.append(
            {
                "file": file,
                "line": int(m["line"]),
                "what": m["what"] or "unreachable",
                "name": m["name"] or "",
                "conf": int(m["conf"] or 100),
                "msg": m["msg"],
            }
        )
    return rows


def vulture_flags(tool: str, rows: list[dict], index: Index) -> list[Flag]:
    """vulture's findings as flags in the oracles' key space."""
    out: list[Flag] = []
    for r in rows:
        what, sym = _place(_VULTURE_KIND.get(r["what"]) or r["what"], r, index)
        out.append(
            Flag(
                tool,
                sym.key if sym else None,
                r["file"],
                r["line"],
                r["name"],
                sym.kind if sym else what,
                "confirmed",
                f"{r['msg']} ({r['conf']}% confidence)",
            )
        )
    return out


def _place(what: str, r: dict, index: Index) -> tuple[str, Symbol | None]:
    """The inventory symbol a finding names, and the finding's kind ("local" for a function-local variable)."""
    if what not in ("function", "method", "class", "variable", "import"):
        return what, None
    sym = index.at(r["file"], r["line"], r["name"])
    if sym is not None and sym.name != r["name"]:
        sym = None
    # a "variable" that is not module-level is a function local; not a symbol this eval grades
    if what == "variable" and sym is not None and sym.kind not in ("variable", "constant"):
        sym = None
    return ("local" if what == "variable" and sym is None else what), sym


def run_skylos(repo: Path) -> list[dict]:
    """Skylos's findings on *repo*: the pinned release the groundtruth harness installs, run as it runs it (an empty
    working directory, tokens removed from the environment, its 600 s timeout)."""
    from eval.dead.groundtruth import ensure_skylos, parse_json_output, run_scanner  # groundtruth imports this module

    meta = ensure_skylos()
    proc = run_scanner([meta["bin"], str(repo.resolve()), "--format", "json"], env=meta["env"])
    payload = parse_json_output(proc.stdout) if proc.status == "ok" else None
    if not isinstance(payload, dict):
        raise RuntimeError(f"skylos gave no JSON ({proc.status}, {proc.returncode}): {proc.stderr[-2000:]}")
    return skylos_rows(payload, repo)


def skylos_rows(payload: dict, repo: Path) -> list[dict]:
    """One row per entry of Skylos's ``unused_*`` lists, its kind read as the groundtruth harness reads it."""
    from eval.dead.groundtruth import SKYLOS_LISTS

    rows = []
    for key, default_rule in SKYLOS_LISTS:
        entries = payload.get(key)
        for e in entries if isinstance(entries, list) else []:
            row = _skylos_row(e, key, default_rule, repo) if isinstance(e, dict) else None
            if row is not None:
                rows.append(row)
    return rows


def _skylos_row(e: dict, key: str, default_rule: str, repo: Path) -> dict | None:
    from eval.dead.groundtruth import finding_kind, repo_relative

    file = repo_relative(str(e.get("file") or ""), repo)
    if not file:
        return None
    name = str(e.get("simple_name") or e.get("name") or "").strip()
    msg = str(e.get("message") or f"{key}: {name}").strip()
    what = finding_kind(str(e.get("rule_id") or default_rule), msg)
    line = str(e.get("line") or 0).split("-", 1)[0]  # a range "12-15" starts at 12, as groundtruth reads it
    return {"file": file, "line": int(line) if line.isdigit() else 0, "name": name, "what": what, "msg": msg}


def skylos_flags(rows: list[dict], index: Index) -> list[Flag]:
    """Skylos's findings as flags in the oracles' key space (one tier, ``confirmed``)."""
    out: list[Flag] = []
    for r in rows:
        what, sym = _place(r["what"], r, index)
        out.append(
            Flag("skylos", sym.key if sym else None, r["file"], r["line"], r["name"], sym.kind if sym else what, "confirmed", r["msg"])
        )
    return out


# ---------------------------------------------------------------- one call for every tool


def tree_digest() -> str:
    """Short digest of this working tree's code as it stands, tracked or not: git's tree hash of pipeline/,
    code_intel/ and search/, built in a scratch index. It is content-addressed, so committing the same code keeps it.

    code-intel builds from the working tree, so its cached flags are only valid for the code that produced them; the
    other arms are frozen checkouts and need no digest.
    """
    code = ["pipeline", "code_intel", "search"]
    with tempfile.TemporaryDirectory() as scratch:
        env = git_env() | {"GIT_INDEX_FILE": str(Path(scratch) / "index")}

        def git(*args: str) -> str:
            return subprocess.run(["git", *args], cwd=WORKING_TREE, capture_output=True, text=True, env=env, check=True).stdout.strip()

        git("read-tree", "HEAD")
        git("add", "-A", "--", *code)
        tree = git("write-tree")
        return hashlib.sha1(" ".join(git("rev-parse", f"{tree}:{d}") for d in code).encode()).hexdigest()[:10]


def run_tool(tool: str, repo: Path, tag: str, index: Index | None = None, cache: bool = True) -> list[Flag]:
    """Flags of *tool* on checkout *repo*. ``tag`` names the run's cache entry under work/flags/."""
    index = index or Index(inventory(repo))
    if tool == "code-intel":
        tag = f"{tag}.{tree_digest()}"
    elif tool == "code-intel-now":  # the checkout moves with main: its flags are valid only for the commit that made them
        head = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=CODE_INTEL_TOOLS[tool], capture_output=True, text=True, env=git_env()
        )
        tag = f"{tag}.{head.stdout.strip()}"
    cache_file = WORK / "flags" / f"{tag}.{tool}.json"
    cached = flags_cache(tag, tool)
    if cache and cached.exists():
        return load_flags(cached, tool)
    if tool in CODE_INTEL_TOOLS:
        # one folder per build: `code-intel build` writes graph.pickle, the manifest and BM25 files NEXT TO the DB,
        # so two builds sharing work/db/ raced on graph.pickle.tmp (a planted build died that way at 02:10)
        db = WORK / "db" / f"{tag}.{tool}" / "graph.db"
        log = WORK / "logs" / f"{tag}.{tool}.build.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        build_code_intel(tool, repo, db, log)
        flags = code_intel_flags(tool, extract_code_intel(tool, db), index)
    elif tool in SKYLOS_TOOLS:
        flags = skylos_flags(run_skylos(repo), index)
    else:
        flags = vulture_flags(tool, run_vulture(repo, VULTURE_TOOLS[tool]), index)
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps([f.as_dict() for f in flags], indent=0))
    return flags


def current_names(per_tool: dict[str, Any]) -> dict[str, Any]:
    """A cached per-tool mapping with every tool under its current name; an entry under the current name wins over
    one under the old name."""
    out = {LEGACY_TOOLS[k]: v for k, v in per_tool.items() if k in LEGACY_TOOLS}
    out.update((k, v) for k, v in per_tool.items() if k not in LEGACY_TOOLS)
    return out


def flags_cache(tag: str, tool: str) -> Path:
    """The cache file of *tool*'s flags for *tag*: under its current name, or under its old name when only that one
    exists."""
    path = WORK / "flags" / f"{tag}.{tool}.json"
    old = _OLD_NAMES.get(tool)
    legacy = WORK / "flags" / f"{tag}.{old}.json" if old else None
    return legacy if legacy is not None and not path.exists() and legacy.exists() else path


def load_flags(path: Path, tool: str) -> list[Flag]:
    """Cached flags, credited to *tool* by its current name."""
    return [Flag(**{**d, "tool": tool}) for d in json.loads(path.read_text())]


GRADED_KINDS = frozenset({"function", "method", "class", "constant", "variable", "nested"})


def graded(flags: list[Flag], tier: str = "confirmed", kinds: frozenset[str] = GRADED_KINDS) -> list[Flag]:
    """The flags an oracle grades: placed on the inventory, of a definition kind, in one tier."""
    return [f for f in flags if f.key and f.tier == tier and f.kind in kinds]
