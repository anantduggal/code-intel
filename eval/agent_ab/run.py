#!/usr/bin/env python3
"""Agent A/B runner: does a coding agent answer code questions better, cheaper or faster with code-intel?

Each task (``tasks/*.yaml``) is run under one or more arms with Claude Code headless
(``claude -p --output-format stream-json``):

* ``A``: grep / read only (Read, Grep, Glob, read-only Bash). No MCP server. Works without code-intel installed.
* ``B``: A + the code-intel MCP server (stdio), pointed at a graph prebuilt from the same commit.
* ``C``: B + a one-paragraph steering note that says when to use the code-intel tools (the adoption question).
* ``P``: A + a placebo MCP server with the same tool names and schemas that returns nothing useful.
* ``K``: S + `code-intel setup --skills` (the skill pack in .claude/skills, its index in CLAUDE.md).
* ``KC``: A + the skill pack and its index only: the skills drive the read-only ``code-intel`` CLI through Bash.
* ``D``: the agent as shipped: its default tools (no web), no code-intel. ``--agent codex`` runs Codex CLI
  (``codex exec``, read-only sandbox) instead of Claude Code; D and DS are the arms both agents have.
* ``DS``: D + `code-intel setup` for that agent (its MCP server entry and rules block), as a user would run it.

Every run happens in a fresh, opaque temp directory that holds only an export of the subject repo at the task's
pinned commit (``git archive``: tracked files, no ``.git``, no history), so nothing from our own folders can leak in.
The graph and the MCP config live outside that directory.

Output, under ``--out``:
* ``results.jsonl``: one row per (task, arm, seed): score, tokens, turns, tool calls, wall time, adoption.
* ``raw/<task>__<arm>__s<seed>.jsonl``: the raw stream-json transcript (and ``.stderr``).
* ``batch.json``: the batch's config (model, code-intel sha, arms, seeds, task ids, the exact claude argv shape).

Resumable: a (task, arm, seed) already in ``results.jsonl`` is skipped unless ``--force``.

Typical use::

    python eval/agent_ab/run.py --smoke --arms A,B --seeds 1 --model claude-sonnet-5-5 --out eval/agent_ab/runs/smoke1
    python eval/agent_ab/report.py eval/agent_ab/runs/smoke1

``--dry-run`` prints the claude commands without running them; ``--claude-bin`` swaps in another binary (tests use
a stub that replays a canned transcript).
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import glob
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from candidates import CANDIDATE_ARMS, candidate_note, load_candidates  # noqa: E402
from codex_agent import codex_argv, parse_codex, server_overrides  # noqa: E402
from pipeline_agent import PIPELINE_ARMS, parse_pipeline, pipeline_argv, pipeline_problem, read_answer  # noqa: E402
from resolve import EDIT_TOOLS, PLAN_ARMS, RESOLVE_TEMPLATE, Hooks  # noqa: E402
from score import extract_answer, score_items  # noqa: E402

REPO_ROOT = HERE.parent.parent  # the code-intel checkout under test
MCP_SERVER_NAME = "codeintel"
MCP_PREFIX = f"mcp__{MCP_SERVER_NAME}__"

READ_ONLY_BASH = [
    "ls",
    "cat",
    "head",
    "tail",
    "wc",
    "find",
    "grep",
    "egrep",
    "rg",
    "sed -n",
    "awk",
    "sort",
    "uniq",
    "cut",
    "tree",
    "file",
    "stat",
    "du",
    "pwd",
    "echo",
    "basename",
    "dirname",
    "realpath",
    "diff",
    "xargs grep",
]
BUILTIN_TOOLS = ["Read", "Grep", "Glob", "Bash"]
CLAUDE_ARMS = ("A", "B", "C", "P", "S", "G", "K", "KC", "D", "DS", "DP", *CANDIDATE_ARMS)
MCP_ARMS = ("B", "C", "P", "S", "K", "DS")  # arms that have an MCP server
REAL_SERVER_ARMS = ("B", "C", "S", "K", "DS")  # arms that serve the real graph
SETUP_ARMS = ("S", "DS")  # the MCP server and rules come from `code-intel setup`, as a user runs it
# K: arm S plus `code-intel setup --skills` (the skill pack in .claude/skills, its index in CLAUDE.md).
# KC: arm A plus the skill pack and its index only (no MCP server, no rules block): the skills drive the read-only
# `code-intel` CLI through Bash, so the run carries no tool definitions. Both get the Skill tool, the CLI on PATH
# and the graph at .code-intel/graph.db in the work dir, where a user's `code-intel build` puts it.
SKILL_ARMS = ("K", "KC")
GRAPH_COPY_ARMS = (*REAL_SERVER_ARMS, "KC", *PIPELINE_ARMS, *PLAN_ARMS)  # arms that get a per-run copy of the graph
TIMEOUT_MARK = "\n[timeout]"  # ends the stderr of a run stopped at --timeout
LINKED_GRAPH_ARMS = (*SKILL_ARMS, *PIPELINE_ARMS)  # the graph at work/.code-intel and the code-intel CLI on PATH
CI_CLI_COMMANDS = ("sites", "callers", "impact", "where", "dead", "why", "trace")  # read-only commands
# the code-intel module an arm needs, and the feature it is: a code-intel without it cannot run the arm
ARM_NEEDS = {
    "S": ("agent/setup.py", "`code-intel setup`"),
    "DS": ("agent/setup.py", "`code-intel setup`"),
    "G": ("agent/grep_hook.py", "`code-intel setup --grep-hook`"),
    "K": ("skills/install.py", "`code-intel setup --skills`"),
    "KC": ("skills/install.py", "`code-intel setup --skills`"),
}
RULES_MARKS = ("<!-- code-intel:start -->", "<!-- code-intel:end -->")
SKILLS_INDEX_MARKS = ("<!-- code-intel-skills:start -->", "<!-- code-intel-skills:end -->")
# KC installs the pack the way `setup --skills` does, without the MCP server and rules block that setup adds
KC_INSTALL = (
    "import sys; from pathlib import Path; from code_intel.skills.install import install_skills; "
    "cs = install_skills(Path(sys.argv[1]), ['claude']); "
    "print('\\n'.join(c.line(Path(sys.argv[1])) for c in cs)); "
    "sys.exit(any(c.action == 'refused' for c in cs))"
)
# D / DS: the agent's own default tool set, not arm A's fixed four. Web tools stay off in every arm: the issue's fix
# is public upstream, and a web search would find it. Claude Code may run read-only commands only (Codex: read-only
# sandbox); `dontAsk` denies anything not allowed here, such as Edit and Write.
# DP: D plus one `code-intel plan` in the prompt (R7, --resolve only); DR: D plus a pipeline's ranked candidates
DEFAULT_TOOL_ARMS = ("D", "DS", *PLAN_ARMS, *CANDIDATE_ARMS)
DEFAULT_TOOLS_ALLOWED = ["Read", "Grep", "Glob", "Task", "TodoWrite", "ToolSearch"]
WEB_TOOLS = ["WebSearch", "WebFetch"]
# arm A's tool restriction is Claude Code's syntax; a pipeline is an arm of its own
AGENT_ARMS = {"claude": CLAUDE_ARMS, "codex": DEFAULT_TOOL_ARMS, "pipeline": PIPELINE_ARMS}
# the files `code-intel setup --agents X` writes: the MCP server entry, and the rules block
SETUP_FILES = {"claude": (".mcp.json", "CLAUDE.md"), "codex": (".codex/config.toml", "AGENTS.md")}
# G: arm A's tools, plus the code-intel Grep hook (`code-intel setup --grep-hook --no-mcp`). No MCP server: the
# graph reaches the agent only through annotations on its own Grep results.
HOOK_ARMS = ("G",)
# Arms whose treatment includes the work dir's own rules file (setup's rules block, the skill index): CLAUDE.md for
# Claude Code, AGENTS.md for Codex. Every other arm reads no rules file: where the work dirs sat under a workspace
# folder with its own rules files and git marker, those rules reached every agent run from the folders above.
RULES_FILE_ARMS = (*SETUP_ARMS, *SKILL_ARMS)
RULES_ABOVE = ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md")  # what Claude Code reads in each folder above its cwd

STEERING_NOTE = (
    "This repository has been indexed by code-intel, a code knowledge graph, available as MCP tools named "
    f"{MCP_PREFIX}*. Use them for structural questions before grepping: `context` for a symbol's callers, callees "
    "and types; `impact` for what breaks if a symbol changes (its blast radius); `query` to find where something is "
    "defined or handled; `dead_code` for unused symbols; `cypher` for anything else about the graph. Tool results "
    "carry file paths and line numbers, so read only the code you need to confirm. The graph can miss some calls "
    "(for example through untyped variables), so confirm with Grep or Read when a result looks incomplete."
)

PROMPT_TEMPLATE = """\
You are answering a question about the code in the current directory, which holds {describe}. \
Do not modify any files.

Question: {question}

{answer_spec}

When you are done, end your reply with exactly one fenced JSON block of this form:
```json
{{"answer": ["path/to/file.py:QualifiedName", "..."]}}
```
Each item is a path relative to the repository root, a colon, and the qualified name inside that file: \
`function_name`, `ClassName`, or `ClassName.method_name` (nested: `Outer.Inner.method`). Use `<module>` for code at \
module level. List each item once. If nothing qualifies, answer with an empty list.
"""
PROMPTS = {"resolve": RESOLVE_TEMPLATE}  # task classes whose prompt is not a question about the code

DEFAULT_ANSWER_SPEC = "Answer with the set of code symbols the question asks for."


# --------------------------------------------------------------------------------------------- tasks / fixtures


def load_fixtures(path: str | None = None) -> dict[str, dict]:
    return yaml.safe_load(Path(path or HERE / "fixtures.yaml").read_text())


def load_tasks(patterns: list[str]) -> list[dict]:
    paths: list[str] = []
    for pat in patterns:
        paths.extend(sorted(glob.glob(pat)))
    tasks = []
    for p in paths:
        t = yaml.safe_load(Path(p).read_text())
        t["_file"] = p
        for k in ("id", "repo", "class", "question", "truth"):
            if k not in t:
                raise SystemExit(f"{p}: missing key {k!r}")
        if not isinstance(t["truth"].get("items"), list):
            raise SystemExit(f"{p}: truth.items must be a list")
        tasks.append(t)
    ids = [t["id"] for t in tasks]
    dup = [i for i, n in Counter(ids).items() if n > 1]
    if dup:
        raise SystemExit(f"duplicate task ids: {dup}")
    return tasks


# --------------------------------------------------------------------------------------------- repos and graphs


def _git(*args: str, cwd: Path | None = None) -> str:
    env = dict(os.environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    out = subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True)
    return out.stdout.strip()


def _fetch_commit(tmp: Path, src: str, sha: str) -> None:
    """``sha`` checked out in a new repo at ``tmp`` with all its ancestors, fetched by sha with no refs and no tags:
    no later commit comes along (from a local repo or a remote one)."""
    tmp.mkdir(parents=True)
    _git("init", "--quiet", cwd=tmp)
    _git("fetch", "--quiet", "--no-tags", src, sha, cwd=tmp)
    _git("checkout", "--quiet", "--detach", "FETCH_HEAD", cwd=tmp)


def _is_shallow(repo: Path) -> bool:
    return _git("rev-parse", "--is-shallow-repository", cwd=repo) == "true"


def _checkout(tmp: Path, name: str, src: str, sha: str, ancestry: bool) -> None:
    """``sha`` checked out at ``tmp``: with its whole ancestry and nothing newer, else as R6 has always fetched it."""
    print(f"[prep] fetch {name} from {src} at {sha[:10]}{' with its ancestry' if ancestry else ''}", flush=True)
    if ancestry:
        _fetch_commit(tmp, src, sha)
    elif Path(src).exists():  # a local clone: cheap full clone
        _git("clone", "--quiet", "--no-checkout", src, str(tmp))
        _git("checkout", "--quiet", sha, cwd=tmp)
    else:  # remote: shallow fetch of just that commit (GitHub serves any reachable sha)
        tmp.mkdir(parents=True)
        _git("init", "--quiet", cwd=tmp)
        _git("remote", "add", "origin", src, cwd=tmp)
        _git("fetch", "--quiet", "--depth", "1", "origin", sha, cwd=tmp)
        _git("checkout", "--quiet", "FETCH_HEAD", cwd=tmp)


def plan_reads_history(args: argparse.Namespace, arms: list[str]) -> bool:
    """R7's arm DP runs `code-intel plan`, which reads the subject's history (resolve.plan_evidence)."""
    return bool(getattr(args, "resolve", False) and set(arms) & set(PLAN_ARMS))


def ensure_source(cache: Path, name: str, fx: dict, local: dict[str, str], ancestry: bool = False) -> Path:
    """A git checkout of the fixture at its sha, under ``cache/src`` (the graph is built from it). With ``ancestry``
    (R7's arm DP, whose `code-intel plan` reads the history) it holds that commit and all its ancestors, and nothing
    newer: no branch, tag or later object, so no plan can see the fix to come."""
    dest = cache / "src" / f"{name}@{fx['sha'][:7]}"
    if (dest / ".git").exists():
        if _git("rev-parse", "HEAD", cwd=dest) == fx["sha"] and not (ancestry and _is_shallow(dest)):
            return dest
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    if tmp.exists():
        shutil.rmtree(tmp)
    _checkout(tmp, name, local.get(name) or fx["url"], fx["sha"], ancestry)
    if _git("rev-parse", "HEAD", cwd=tmp) != fx["sha"]:
        raise SystemExit(f"{name}: checkout is not at {fx['sha']}")
    tmp.rename(dest)
    return dest


def ensure_export(cache: Path, name: str, fx: dict, src: Path) -> Path:
    """Tracked files only, no .git: the template every run's work dir is copied from."""
    dest = cache / "export" / f"{name}@{fx['sha'][:7]}"
    if (dest / ".complete").exists():
        return dest
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    arch = subprocess.run(["git", "archive", "--format=tar", fx["sha"]], cwd=src, check=True, capture_output=True)
    subprocess.run(["tar", "-x", "-C", str(dest)], input=arch.stdout, check=True)
    (dest / ".complete").write_text(fx["sha"])
    return dest


def repo_files(export: Path) -> set[str]:
    out = set()
    for p in export.rglob("*"):
        if p.is_file() and p.name != ".complete":
            out.add(p.relative_to(export).as_posix())
    return out


def code_intel_version(ci_root: Path) -> str:
    try:
        sha = _git("rev-parse", "--short=12", "HEAD", cwd=ci_root)
        dirty = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no", "--", "code_intel", "pipeline", "search"],
            cwd=ci_root,
            capture_output=True,
            text=True,
        ).stdout.strip()
        return sha + ("-dirty" if dirty else "")
    except (subprocess.CalledProcessError, FileNotFoundError):
        return "unknown"


def ensure_ci_ref(cache: Path, ref: str) -> tuple[Path, str]:
    """``--ci-ref SRC@SHA``: a checkout of code-intel at SHA (SRC a local repo or a URL) under ``cache/src``, with
    its own venv from its own lockfile. The batch serves and builds graphs with it."""
    src, _, sha = ref.rpartition("@")
    if not src or len(sha) < 7:
        raise SystemExit(f"--ci-ref must be SRC@SHA, got {ref!r}")
    if Path(src).exists():
        sha = _git("rev-parse", f"{sha}^{{commit}}", cwd=Path(src))
    elif len(sha) != 40:
        raise SystemExit("--ci-ref with a remote SRC needs the full 40-character sha")
    root = ensure_source(cache, "ci-under-test", {"sha": sha, "url": src}, {})
    ci_python(root, None)  # its own venv from its own lockfile (one sync path: see ci_python)
    return root, sha[:12]


LOCK_STAMP = ".agent-ab-uv-lock.sha1"


def ci_python(ci_root: Path, explicit: str | None) -> str:
    """The interpreter of the code-intel under test, synced to its own uv.lock.

    An existing .venv is re-synced when uv.lock changed since the harness last synced it. Without that check, a venv
    synced before a dependency landed builds every graph with an ImportError: after main added pyarrow (bulk copy
    into Kuzu), a week-old .venv failed every B/S/G graph build with "No module named 'pyarrow'". ``--inexact`` keeps
    packages the lock does not name (a dev overlay's pytest), so a sync never removes a tool someone is using.

    Only another checkout (``--ci-ref``) is synced. The checkout the harness runs from serves with this interpreter, and
    nothing is synced or written there: a sync replaces packages under the running interpreter. On CI's Python 3.11
    job, the test suite's own venv was synced to 3.12 mid-run, and every module not yet imported was gone. Whoever
    starts the harness syncs its venv first."""
    if explicit:
        return explicit
    if ci_root.resolve() == REPO_ROOT.resolve():
        return sys.executable
    venv = ci_root / ".venv" / "bin" / "python"
    lock = ci_root / "uv.lock"
    stamp = ci_root / ".venv" / LOCK_STAMP
    want = hashlib.sha1(lock.read_bytes()).hexdigest() if lock.exists() else ""
    have = stamp.read_text().strip() if stamp.exists() else ""
    if not venv.exists() or (want and have != want):
        why = "no .venv" if not venv.exists() else "uv.lock changed since the last sync"
        print(f"[prep] uv sync in {ci_root} ({why})", flush=True)
        subprocess.run(["uv", "sync", "--python", "3.12", "--frozen", "--inexact"], cwd=ci_root, check=True)
        if want:
            stamp.write_text(want + "\n")
    return str(venv)


def preflight_server(py: str, export: Path, db: Path, timeout: int = 120) -> str:
    """Start the code-intel MCP server the way a B/C run does (cwd = a copy of the subject checkout, the graph a
    private copy) and complete an MCP initialize. Returns '' on success, else the reason."""
    base = Path(tempfile.mkdtemp(prefix="ab-pre-"))
    try:
        work = base / "w"
        shutil.copytree(export, work, ignore=shutil.ignore_patterns(".complete"))
        shutil.copytree(db.parent, base / "g", ignore=shutil.ignore_patterns("build.log", ".complete"))
        cfg = mcp_config("B", py, base / "g" / db.name)["mcpServers"][MCP_SERVER_NAME]
        # which code_intel does the server's interpreter import from the subject cwd? It must be the install under
        # test: a subject with its own code_intel/ would otherwise be served (a crash, or silently the wrong code)
        flags = cfg["args"][: cfg["args"].index("-m")]
        where = subprocess.run(
            [cfg["command"], *flags, "-c", "import code_intel; print(code_intel.__file__)"],
            cwd=str(work),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        loaded = Path(where.stdout.strip() or "/nonexistent").resolve()
        if where.returncode != 0 or work.resolve() in loaded.parents:
            return f"the server would import code_intel from {loaded} (expected the install under test)"
        init = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "agent-ab-preflight", "version": "0"}},
        }
        try:
            p = subprocess.run(
                [cfg["command"], *cfg["args"]],
                cwd=str(work),
                input=json.dumps(init) + "\n",
                capture_output=True,
                text=True,
                timeout=timeout,
                env={**os.environ, **cfg.get("env", {})},
            )
        except subprocess.TimeoutExpired:
            return f"no reply to initialize within {timeout}s"
        for ln in p.stdout.splitlines():
            try:
                msg = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if msg.get("id") == 1 and "result" in msg:
                return ""
        tail = (p.stderr or "").strip().splitlines()[-3:]
        return f"exit {p.returncode}, no initialize result; stderr tail: {' | '.join(tail)}"
    finally:
        shutil.rmtree(base, ignore_errors=True)


# Until the build fix merges, `code-intel build --repo X` parses no TS/JS; it does only for a tree mounted with
# --frontend at frontend/ (orchestrator 14:3x). So a TS/JS subject is built as `--repo <empty stub> --frontend X`, its
# graph names files frontend/src/x.ts, and score_answer strips that mount from answers, for every arm alike.
FRONTEND_LANGS = frozenset({"tsjs"})
FRONTEND_MOUNT = "frontend/"
LANG_SUFFIXES = {
    "python": (".py",),
    "java": (".java",),
    "go": (".go",),
    "rust": (".rs",),
    "tsjs": (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"),
}
# definitions per file suffix in a graph, read-only, in code-intel's own Python
_COUNT_DEFS = (
    "import collections, json, sys\n"
    "import kuzu\n"
    "from code_intel.db import open_database\n"
    "res = kuzu.Connection(open_database(sys.argv[1], read_only=True)).execute(\n"
    "    \"MATCH (n:CodeNode) WHERE n.kind IN ['Function', 'Method', 'Class'] RETURN n.file_path\")\n"
    "c = collections.Counter()\n"
    "while res.has_next():\n"
    "    c['.' + (res.get_next()[0] or '').rsplit('.', 1)[-1]] += 1\n"
    "print(json.dumps(c))\n"
)


def _build_argv(py: str, gdir: Path, src: Path, db: Path, frontend: bool) -> list[str]:
    """`code-intel build`; with frontend, on an empty stub repo with the subject mounted at frontend/."""
    if not frontend:
        return [py, "-m", "code_intel.cli", "build", "--repo", str(src), "--db", str(db)]
    stub = gdir / "stub"
    stub.mkdir()
    ident = {
        "GIT_AUTHOR_NAME": "stub",
        "GIT_AUTHOR_EMAIL": "stub@invalid",
        "GIT_COMMITTER_NAME": "stub",
        "GIT_COMMITTER_EMAIL": "stub@invalid",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }
    for cmd in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "empty backend"]):
        subprocess.run(["git", "-C", str(stub), *cmd], check=True, env={**os.environ, **ident})
    return [py, "-m", "code_intel.cli", "build", "--repo", str(stub), "--frontend", str(src), "--db", str(db)]


def published_db(db: Path) -> Path:
    """The database a ``--db`` path names: ``graphs/<rev>/graph.db`` when its folder's CURRENT names a revision that
    exists (code-intel since graph revisions), else ``db`` (older code-intel). The harness serves both versions, so
    it reads CURRENT itself rather than importing either one's resolver; code-intel's own commands resolve ``--db``."""
    try:
        rev = str(json.loads((db.parent / "CURRENT").read_text())["rev"])
    except (OSError, ValueError, KeyError, TypeError):
        return db
    target = db.parent / "graphs" / rev / db.name
    return target if target.parent.is_dir() else db


def graph_health(py: str, db: Path, languages: set[str]) -> str:
    """'' when the graph has definitions in every language its tasks ask about, else why not (A11: an empty TS/JS
    graph would score the code-intel arms on nothing). The counts are kept next to the graph."""
    p = subprocess.run([py, "-P", "-c", _COUNT_DEFS, str(published_db(db))], capture_output=True, text=True)
    if p.returncode:
        return f"cannot read the graph: {p.stderr.strip()[-200:]}"
    counts = json.loads(p.stdout)
    (db.parent / "health.json").write_text(json.dumps(counts, indent=1, sort_keys=True))
    empty = [lang for lang in sorted(languages & set(LANG_SUFFIXES)) if not sum(counts.get(x, 0) for x in LANG_SUFFIXES[lang])]
    return f"no {', '.join(empty)} definitions in {db.parent.name}" if empty else ""


def ensure_graph(cache: Path, name: str, fx: dict, src: Path, py: str, ci_ver: str, rebuild: bool, frontend: bool = False) -> Path:
    """Build (once per subject sha × code-intel version) the graph the B/C arms serve."""
    gdir = cache / "graphs" / f"{name}@{fx['sha'][:7]}__ci-{ci_ver}{'__fe' if frontend else ''}"
    db = gdir / "graph.db"
    if (gdir / ".complete").exists() and not rebuild and not ci_ver.endswith("-dirty"):
        return db
    if gdir.exists():
        shutil.rmtree(gdir)
    gdir.mkdir(parents=True)
    print(f"[prep] build graph {gdir.name}", flush=True)
    t0 = time.time()
    log = gdir / "build.log"
    with log.open("w") as fh:
        r = subprocess.run(_build_argv(py, gdir, src, db, frontend), cwd=str(gdir), stdout=fh, stderr=subprocess.STDOUT)
    if r.returncode != 0:
        raise SystemExit(f"graph build failed for {name}; see {log}")
    (gdir / ".complete").write_text(json.dumps({"ci": ci_ver, "sha": fx["sha"], "build_s": round(time.time() - t0, 1)}))
    return db


def prepare_graph(args: argparse.Namespace, arms: list[str], subject: tuple, py: str, ci_ver: str, export: Path, langs: set[str]) -> Path:
    """One subject's graph, ready for the arms: built (TS/JS mounted), healthy in its tasks' languages, the MCP
    server answering, and arm G's hook index built. Any failure stops the batch before a run starts."""
    cache, name, fx, src = subject
    db = ensure_graph(cache, name, fx, src, py, ci_ver, args.rebuild_graphs, frontend=bool(langs & FRONTEND_LANGS))
    why = graph_health(py, db, langs)
    if why:
        raise SystemExit(f"[graph-health] {why}: the batch stops (no arm runs on an empty graph)")
    if any(a in REAL_SERVER_ARMS for a in arms) and not args.dry_run and not args.skip_preflight:
        why = preflight_server(py, export, db)
        if why:
            raise SystemExit(f"[preflight] code-intel MCP server does not start for {name}: {why}")
        print(f"[preflight] {name}: MCP server answers initialize", flush=True)
    if any(a in HOOK_ARMS for a in arms) and not args.dry_run:
        ensure_hook_index(py, db, export)
    return db


def ensure_hook_index(py: str, gdb: Path, export: Path) -> Path:
    """Arm G: the grep-hook index of a cached graph, built once (from the export, whose file stats every work dir
    keeps: copytree copies mtimes)."""
    idx = gdb.parent / "grep_hook.sqlite"
    pk = published_db(gdb).parent / "graph.pickle"
    if idx.exists() and pk.exists() and idx.stat().st_mtime_ns >= pk.stat().st_mtime_ns:
        return idx
    r = subprocess.run(
        [py, "-P", "-m", "code_intel.agent.grep_index", "--db", str(gdb), "--repo", str(export), "--out", str(idx), "--python", py],
        capture_output=True,
        text=True,
        cwd=str(gdb.parent),
        check=False,
    )
    if r.returncode != 0:
        raise SystemExit(f"[prep] grep-hook index failed for {gdb.parent.name}: {(r.stderr or r.stdout)[-400:]}")
    print(f"[prep] grep-hook index {gdb.parent.name}: {r.stdout.strip().splitlines()[-1]}", flush=True)
    return idx


# --------------------------------------------------------------------------------------------- one run


RANKED_K = 10  # impact tasks are graded at a fixed k (F1@k); unranked set-F1 shows false drops on longer lists
RANKED_NOTE = (
    "Rank the list: the most directly affected first (direct callers before indirect ones). List all "
    "you find; only the first {k} items are scored."
)


def task_k(task: dict) -> int | None:
    sc = task.get("scoring") or {}
    if sc.get("metric") == "set_f1":
        return None
    if sc.get("metric") == "f1_at_k" or task["class"] == "impact":
        return int(sc.get("k", RANKED_K))
    return None


def score_answer(task: dict, answer: list | None, files: set[str] | None) -> dict:
    """The row fields a task's metric gives (one place, so run.py and reparse.py always agree).

    Localization and change tasks (`scoring: {metric: loc}`) are scored like the retrieval tier: the headline is
    func@10 (every gold function in the first 10), with the rest of the ladder's metrics under `loc`."""
    sc = task.get("scoring") or {}
    if sc.get("metric") == "swebench":  # R7: SWE-bench's tests grade the patch later (r7_predictions.py)
        return {"metric": "resolved", "f1": None, "resolved": None}
    answer = _unmount(task, answer, files)
    if sc.get("metric") == "loc":
        truth = task["truth"]
        score = score_items(answer or [], truth["items"], files, None, int(sc.get("k", 10)), truth.get("files"))
        loc = score["loc"]
        return {
            "metric": "func@10",
            "f1": loc["func@10"],
            "precision": loc["site_precision"],
            "recall": loc["recall@10"],
            "f1_set": score["lenient"]["f1"],
            "f1_strict": score["strict"]["f1"],
            "score": score,
            "loc": loc,
        }
    k = task_k(task)
    score = score_items(answer or [], task["truth"]["items"], files, k)
    head = score["at_k"] if k else score["lenient"]
    return {
        "metric": f"f1@{k}" if k else "set_f1",
        "f1": head["f1"],
        "precision": head["precision"],
        "recall": head["recall"],
        "f1_set": score["lenient"]["f1"],
        "f1_strict": score["strict"]["f1"],
        "score": score,
    }


def _unmount(task: dict, answer: list | None, files: set[str] | None) -> list | None:
    """A TS/JS task's graph names files under frontend/ (FRONTEND_MOUNT), so strip that mount from the answer, unless
    the repo has a frontend/ of its own."""
    if task.get("language") not in FRONTEND_LANGS or not answer or any(f.startswith(FRONTEND_MOUNT) for f in files or ()):
        return answer
    return [a.removeprefix(FRONTEND_MOUNT) if isinstance(a, str) else a for a in answer]


def build_prompt(task: dict, fx: dict) -> str:
    return PROMPTS.get(task["class"], PROMPT_TEMPLATE).format(
        describe=fx["describe"],
        question=task["question"].strip(),
        answer_spec=(task.get("answer_spec") or DEFAULT_ANSWER_SPEC).strip()
        + ("\n" + RANKED_NOTE.format(k=task_k(task)) if task_k(task) else ""),
    )


def mcp_config(arm: str, py: str, db_copy: Path | None, specs: Path | None = None) -> dict:
    if arm in ("B", "C"):
        return {
            "mcpServers": {
                MCP_SERVER_NAME: {
                    "type": "stdio",
                    "command": py,
                    # -P: the server starts in the subject checkout; without it
                    # `python -m` puts that cwd first on sys.path, so a subject that
                    # has its own code_intel/ (or rich/, click/, ...) package shadows
                    # the install under test (full1: every code-intel B/C run failed)
                    "args": ["-P", "-m", "code_intel.mcp.server", "--db", str(db_copy)],
                    "env": {"PYTHONUNBUFFERED": "1"},
                }
            }
        }
    if arm == "P":
        return {
            "mcpServers": {
                MCP_SERVER_NAME: {
                    "type": "stdio",
                    "command": py,
                    "args": [str(HERE / "placebo_server.py"), "--specs", str(specs)],
                    "env": {"PYTHONUNBUFFERED": "1"},
                }
            }
        }
    return {"mcpServers": {}}


def claude_tools(arm: str, tool_search: bool) -> tuple[list[str], list[str]]:
    """(the --tools restriction, empty for the default set; the --allowedTools list) of an arm."""
    read_only_bash = [f"Bash({c}:*)" for c in READ_ONLY_BASH]
    mcp = [f"mcp__{MCP_SERVER_NAME}"] if arm in MCP_ARMS else []
    if arm in DEFAULT_TOOL_ARMS:
        return [], DEFAULT_TOOLS_ALLOWED + read_only_bash + mcp
    # Claude Code's default: MCP tool schemas are deferred behind ToolSearch and loaded on demand. Without ToolSearch
    # in --tools, tool search is off and every MCP schema is in the prompt from turn 1 (debug log: "Tool search
    # disabled: ToolSearchTool is not available", "0/0 deferred tools").
    search = ["ToolSearch"] if tool_search else []
    # A skill arm needs the Skill tool in --tools (else its skills are listed but can never be invoked), and the
    # read-only code-intel CLI its procedures call allowed in Bash.
    skill = ["Skill"] if arm in SKILL_ARMS else []
    cli = [f"Bash(code-intel {c}:*)" for c in CI_CLI_COMMANDS] if skill else []
    return BUILTIN_TOOLS + skill + search, BUILTIN_TOOLS[:3] + read_only_bash + mcp + skill + cli + search


def skill_isolation(args: argparse.Namespace, arm: str, work: Path | None = None) -> list[str]:
    """Skills off in every arm but K / KC. `--disable-slash-commands` removes the Skill tool and every skill (claude
    --help: "Disable all skills and commands"), so a skill arm switches Claude Code's bundled skills off one by one
    instead, and the pack is the only skill listed (names from the batch's init probe). An arm whose treatment is the
    work dir's own CLAUDE.md excludes the rules files above it (claude_env turns them all off for the other arms); one
    --settings carries both."""
    settings: dict[str, Any] = {}
    off = getattr(args, "bundled_skills", None) or []
    if arm in SKILL_ARMS and off:
        settings["skillOverrides"] = dict.fromkeys(off, "off")
    if arm in RULES_FILE_ARMS and work is not None:
        settings["claudeMdExcludes"] = rules_above(work)
    flags = [] if arm in SKILL_ARMS else ["--disable-slash-commands"]
    return flags + (["--settings", json.dumps(settings)] if settings else [])


def rules_above(work: Path) -> list[str]:
    """Every rules file Claude Code could read for a run in ``work`` other than the work dir's own: those of each
    folder above it (as the agent sees them: symlinks resolved, /tmp is /private/tmp on macOS), and the user's."""
    return [str(d / f) for d in work.resolve().parents for f in RULES_ABOVE] + [str(Path.home() / ".claude" / "CLAUDE.md")]


def claude_env(arm: str, work: Path) -> dict[str, str]:
    """The isolation every Claude Code run gets: no auto-memory (one per project, so runs under one
    folder shared it), and no CLAUDE.md, except that an arm whose treatment is the work dir's own keeps it
    (skill_isolation excludes the ones above). No git status or git instructions in the prompt: Claude Code takes the
    repository a work dir sits in as the project and put that repository's status in every prompt (a probe of the
    first request: 576 chars of it, gone with this switch). Git commands the agent or its MCP server runs stop at the
    work dir instead of finding that repository."""
    env = {
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS": "1",
        "GIT_CEILING_DIRECTORIES": str(work.resolve().parent),
    }
    return env if arm in RULES_FILE_ARMS else {**env, "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1"}


def isolation_flags(args: argparse.Namespace, arm: str, work: Path | None) -> list[str]:
    """--isolation settings: project settings only (G keeps the work dir's local settings, where
    its hook is), plus skill_isolation; bare: claude --bare; none: the caller's full config."""
    if args.isolation == "settings":
        return ["--setting-sources", "project,local" if arm in HOOK_ARMS else "project", *skill_isolation(args, arm, work)]
    return ["--bare"] if args.isolation == "bare" else []


def claude_argv(args: argparse.Namespace, arm: str, prompt: str, mcp_cfg_path: Path, work: Path | None = None) -> list[str]:
    tools, allowed = claude_tools(arm, getattr(args, "tool_search", False))
    allowed += EDIT_TOOLS if getattr(args, "resolve", False) else []  # R7: the agent fixes the issue
    argv = [
        args.claude_bin,
        "-p",
        prompt,
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        args.model,
        "--max-turns",
        str(args.max_turns),
        "--strict-mcp-config",
        "--mcp-config",
        str(mcp_cfg_path),
        *(["--tools", ",".join(tools)] if tools else []),
        "--allowedTools",
        ",".join(allowed),
        *(["--disallowedTools", ",".join(WEB_TOOLS)] if arm in DEFAULT_TOOL_ARMS else []),  # the others list their tools
        "--permission-mode",
        "dontAsk",
        "--no-session-persistence",
    ]
    argv += isolation_flags(args, arm, work)
    if args.effort:
        argv += ["--effort", args.effort]
    if args.max_budget_usd:
        argv += ["--max-budget-usd", str(args.max_budget_usd)]
    if arm == "C":
        argv += ["--append-system-prompt", STEERING_NOTE]
    if arm in HOOK_ARMS:
        argv += ["--include-hook-events"]  # hook_started / hook_response events in the transcript
    return argv


def parse_stream(lines: list[str]) -> dict[str, Any]:
    """Pull tokens, turns, tool calls, the final text and MCP status out of a stream-json transcript."""
    tool_calls: Counter[str] = Counter()
    ci_seq: list[str] = []
    cli_seq: list[str] = []  # `code-intel <cmd>` Bash calls (skill arms)
    skill_seq: list[str] = []  # skills invoked (Skill tool) or read (a SKILL.md file)
    seqs = {"mcp": ci_seq, "cli": cli_seq, "skill": skill_seq}
    order: list[str] = []  # every tool call in order, a code-intel or skill call by its kind ("mcp", "cli", "skill")
    final_text = ""
    last_assistant_text = ""
    result: dict[str, Any] = {}
    init: dict[str, Any] = {}
    assistant_msgs = 0
    per_request_in: list[int] = []  # prompt size of each model request (input + cache write + cache read)
    usage_sum = Counter()
    seen_msg_ids: set[str] = set()
    tool_errors = 0
    ci_ids: set[str] = set()
    ci_errors = 0
    hook_events: Counter[str] = Counter()
    hook_errors = 0
    hook_ctx_chars = 0
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            ev = json.loads(ln)
        except json.JSONDecodeError:
            continue
        typ = ev.get("type")
        if typ == "system" and ev.get("subtype") == "init":
            init = ev
        elif typ == "system" and ev.get("subtype") == "hook_response":
            he = ev.get("hook_event") or "?"
            hook_events[he] += 1
            if ev.get("outcome") not in (None, "success") or ev.get("exit_code") not in (None, 0):
                hook_errors += 1
            if he == "PostToolUse" and ev.get("stdout"):
                try:
                    hso = json.loads(ev["stdout"]).get("hookSpecificOutput") or {}
                    hook_ctx_chars += len(hso.get("additionalContext") or "")
                except (json.JSONDecodeError, AttributeError):
                    pass
        elif typ == "assistant":
            msg = ev.get("message") or {}
            mid = msg.get("id")
            if mid and mid not in seen_msg_ids:
                seen_msg_ids.add(mid)
                assistant_msgs += 1
                u = msg.get("usage") or {}
                req_in = sum(int(u.get(k, 0) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
                per_request_in.append(req_in)
                for k, v in u.items():
                    if isinstance(v, (int, float)):
                        usage_sum[k] += v
            texts = []
            for blk in msg.get("content") or []:
                if blk.get("type") == "tool_use":
                    name = blk.get("name", "?")
                    tool_calls[name] += 1
                    kind, called = classify_call(name, blk.get("input") or {})
                    order.append(kind or name)
                    if kind:
                        seqs[kind].append(called)
                    if kind in ("mcp", "cli") and blk.get("id"):
                        ci_ids.add(blk["id"])
                elif blk.get("type") == "text":
                    texts.append(blk.get("text", ""))
            if texts:
                last_assistant_text = "\n".join(texts)
        elif typ == "user":
            for blk in (ev.get("message") or {}).get("content") or []:
                if isinstance(blk, dict) and blk.get("type") == "tool_result" and blk.get("is_error"):
                    tool_errors += 1
                    ci_errors += blk.get("tool_use_id") in ci_ids
        elif typ == "result":
            result = ev
    final_text = result.get("result") or last_assistant_text
    usage = result.get("usage") or dict(usage_sum)
    inp = int(usage.get("input_tokens", 0) or 0)
    cc = int(usage.get("cache_creation_input_tokens", 0) or 0)
    cr = int(usage.get("cache_read_input_tokens", 0) or 0)
    out = int(usage.get("output_tokens", 0) or 0)
    mcp_status = {s.get("name"): s.get("status") for s in (init.get("mcp_servers") or [])}
    ci_tools_listed = sorted(t[len(MCP_PREFIX) :] for t in (init.get("tools") or []) if t.startswith(MCP_PREFIX))
    return {
        "final_text": final_text,
        "result_subtype": result.get("subtype"),
        "is_error": bool(result.get("is_error")) if result else True,
        "num_turns": result.get("num_turns", assistant_msgs),
        "duration_ms": result.get("duration_ms"),
        "duration_api_ms": result.get("duration_api_ms"),
        "cost_usd": result.get("total_cost_usd"),
        "tokens": {
            "input": inp,
            "cache_creation": cc,
            "cache_read": cr,
            "output": out,
            "total_in": inp + cc + cr,
            "total": inp + cc + cr + out,
        },
        "first_turn_in": per_request_in[0] if per_request_in else 0,
        "n_requests": len(per_request_in),
        "per_request_in": per_request_in,
        "tool_calls": dict(tool_calls),
        "n_tool_calls": sum(tool_calls.values()),
        **call_fields(ci_seq, cli_seq, skill_seq, order),
        "tool_errors": tool_errors,
        "ci_errors": ci_errors,
        "mcp_status": mcp_status,
        "ci_tools_listed": ci_tools_listed,
        **init_fields(init),
        "has_init": bool(init),
        "has_result_event": bool(result),
        "hook_events": dict(hook_events),
        "hook_errors": hook_errors,
        "hook_ctx_chars": hook_ctx_chars,
    }


def _setup_servers(cfg: Path) -> dict:
    """The MCP servers a setup-written config declares (Claude Code's .mcp.json, Codex's .codex/config.toml)."""
    if cfg.suffix == ".toml":
        return tomllib.loads(cfg.read_text()).get("mcp_servers") or {}
    return json.loads(cfg.read_text()).get("mcpServers") or {}


def apply_setup(py: str, work: Path, db_copy: Path, side: Path, agent: str = "claude") -> tuple[Path, dict]:
    """Arms S / DS: run `code-intel setup --agents <agent>` in the work dir; return the server config it wrote and a
    summary."""
    p = subprocess.run(
        [py, "-P", "-m", "code_intel.cli", "setup", "--repo", str(work), "--db", str(db_copy), "--agents", agent, "--python", py],
        cwd=str(side),
        capture_output=True,
        text=True,
        timeout=300,
    )
    if p.returncode != 0:
        raise RuntimeError(f"code-intel setup failed (exit {p.returncode}): {(p.stderr or p.stdout)[-400:]}")
    cfg_name, rules_name = SETUP_FILES[agent]
    cfg = work / cfg_name
    servers = _setup_servers(cfg)
    if MCP_SERVER_NAME not in servers:
        raise RuntimeError(f"code-intel setup wrote no {MCP_SERVER_NAME!r} server: {sorted(servers)}")
    block = marked_block((work / rules_name).read_text(), RULES_MARKS)
    if not block:
        raise RuntimeError(f"code-intel setup wrote no rules block into {rules_name}")
    return cfg, {**rules_info(block), "setup_output": p.stdout[-600:]}


def marked_block(md: str, marks: tuple[str, str]) -> str:
    """The text from the start mark up to the end mark, or '' when either is missing."""
    i, j = md.find(marks[0]), md.find(marks[1])
    return md[i:j] if i != -1 and j > i else ""


def rules_info(block: str) -> dict:
    return {"setup_rules_lines": block.count("\n") + 1, "setup_rules_sha": hashlib.sha256(block.encode()).hexdigest()[:12]}


def skills_setup_cmd(py: str, work: Path, arm: str, db_copy: Path) -> list[str]:
    if arm == "K":  # `code-intel setup` exactly as a user runs it, with the skill pack
        return [
            py,
            "-P",
            "-m",
            "code_intel.cli",
            "setup",
            "--repo",
            str(work),
            "--db",
            str(db_copy),
            "--agents",
            "claude",
            "--python",
            py,
            "--skills",
        ]
    return [py, "-P", "-c", KC_INSTALL, str(work)]


def apply_skills_setup(py: str, work: Path, arm: str, db_copy: Path, side: Path) -> tuple[Path | None, dict]:
    """Arms K / KC. K: `code-intel setup --agents claude --skills` (MCP server, rules block, skill pack, skill index).
    KC: the skill pack and its index only, no MCP server and no rules. Both: the graph at work/.code-intel (a link to
    this run's copy), where the CLI looks by default. Returns K's .mcp.json (KC: None) and a summary."""
    (work / ".code-intel").symlink_to(db_copy.parent, target_is_directory=True)
    p = subprocess.run(skills_setup_cmd(py, work, arm, db_copy), cwd=str(side), capture_output=True, text=True, timeout=300, check=False)
    if p.returncode != 0:
        raise RuntimeError(f"skills setup failed for {arm} (exit {p.returncode}): {(p.stderr or p.stdout)[-400:]}")
    skills = sorted(d.name for d in (work / ".claude" / "skills").iterdir() if (d / "SKILL.md").is_file())
    md = (work / "CLAUDE.md").read_text()
    index, rules = marked_block(md, SKILLS_INDEX_MARKS), marked_block(md, RULES_MARKS)
    if not skills or not index:
        raise RuntimeError(f"skills setup for {arm} wrote no pack or no index: skills={skills}")
    has_mcp = (work / ".mcp.json").exists()
    if (arm == "K") != bool(rules) or (arm == "K") != has_mcp:
        raise RuntimeError(f"arm {arm}: unexpected MCP/rules state (rules block {bool(rules)}, .mcp.json {has_mcp})")
    info = {
        "skills_installed": skills,
        "skills_index_sha": hashlib.sha256(index.encode()).hexdigest()[:12],
        "skills_setup_output": p.stdout[-600:],
    }
    return (work / ".mcp.json", info | rules_info(rules)) if arm == "K" else (None, info)


def first_init_event(argv: list[str], cwd: Path, env: dict[str, str], timeout: float = 120) -> dict:
    """Start Claude Code and return its init event, then stop it. With a dead API address no request is ever sent,
    and Claude Code retries for minutes, so the process is stopped as soon as init is printed."""
    proc = subprocess.Popen(
        argv, cwd=str(cwd), env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, text=True
    )
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    try:
        assert proc.stdout is not None
        events = (_json_line(ln) for ln in proc.stdout)
        return next((ev for ev in events if ev.get("type") == "system" and ev.get("subtype") == "init"), {})
    finally:
        timer.cancel()
        proc.kill()
        proc.wait()


def _json_line(line: str) -> dict:
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        return {}
    return ev if isinstance(ev, dict) else {}


def probe_bundled_skills(claude_bin: str) -> list[str]:
    """The skills Claude Code lists by itself (bundled with this version), from the init event of a start that never
    reaches the API (a dead local base URL; init is printed before the first request)."""
    d = Path(tempfile.mkdtemp(prefix="ab-skillprobe-"))
    try:
        env = dict(os.environ, ANTHROPIC_BASE_URL="http://127.0.0.1:9", ANTHROPIC_API_KEY="probe")
        env.pop("CLAUDECODE", None)
        ev = first_init_event(
            [
                claude_bin,
                "-p",
                "x",
                "--output-format",
                "stream-json",
                "--verbose",
                "--max-turns",
                "1",
                "--tools",
                "Read,Skill",
                "--setting-sources",
                "project,local",
                "--strict-mcp-config",
                "--mcp-config",
                '{"mcpServers":{}}',
                "--no-session-persistence",
            ],
            d,
            env,
        )
        if not ev:
            raise SystemExit("[prep] no init event from the skill probe")
        return sorted(ev.get("skills") or [])
    finally:
        shutil.rmtree(d, ignore_errors=True)


def skill_problem(arm: str, row: dict) -> str:
    """A K/KC run where the Skill tool or the pack is missing from init is not a skill run: never score it as one."""
    if arm not in SKILL_ARMS or not row.get("has_init"):
        return ""
    listed = set(row.get("init_skills") or [])
    missing = sorted(set(row.get("skills_installed") or []) - listed)
    extra = sorted(n for n in listed if not n.startswith("code-intel-"))
    problems = [
        ("Skill" not in (row.get("init_tools") or []), "Skill tool missing from init"),
        (bool(missing), f"pack skills not listed in init: {missing}"),
        (bool(extra), f"skills other than the pack listed: {extra}"),
    ]
    return next((why for bad, why in problems if bad), "")


def call_fields(ci_seq: list[str], cli_seq: list[str], skill_seq: list[str], order: list[str]) -> dict[str, Any]:
    """A run's code-intel use: MCP tool calls and `code-intel` CLI calls both count; skills are counted apart.
    `skill_before_grep`: a skill was used before the first Grep (None: no skill was used)."""
    first_grep = order.index("Grep") if "Grep" in order else len(order)
    return {
        "n_ci_calls": len(ci_seq) + len(cli_seq),
        "ci_sequence": ci_seq,
        "cli_sequence": cli_seq,
        "skill_sequence": skill_seq,
        "used_skill": bool(skill_seq),
        "used_ci": bool(ci_seq or cli_seq),
        "skill_before_grep": order.index("skill") < first_grep if skill_seq else None,
    }


def init_fields(init: dict) -> dict[str, Any]:
    """What the agent was given at start: its tools and skills (the skill arms' validity check), and its model."""
    return {"init_tools": list(init.get("tools") or []), "init_skills": list(init.get("skills") or []), "model_reported": init.get("model")}


def classify_call(name: str, inp: dict) -> tuple[str, str]:
    """(kind, what was called) of one tool call: 'mcp' (a code-intel MCP tool), 'cli' (a `code-intel <cmd>` Bash call,
    the skill arms' route to the graph), 'skill' (a skill invoked with the Skill tool, or its SKILL.md read), or ''."""
    command, path = str(inp.get("command", "")).strip(), str(inp.get("file_path", ""))
    if name.startswith(MCP_PREFIX):
        return "mcp", name[len(MCP_PREFIX) :]
    if name == "Bash" and command.startswith("code-intel "):
        return "cli", command.split()[1]
    if name == "Skill":
        return "skill", str(next((inp[k] for k in ("skill", "command", "name") if inp.get(k)), "?"))
    if name == "Read" and path.endswith("/SKILL.md"):
        return "skill", "read:" + path.rsplit("/", 2)[-2]
    return "", ""


def apply_hook_setup(py: str, work: Path, gdb: Path, side: Path) -> dict:
    """Arm G: `code-intel setup --grep-hook --no-mcp` in the work dir, against the cached graph (its hook index is
    prebuilt, so setup only writes .claude/settings.local.json)."""
    p = subprocess.run(
        [
            py,
            "-P",
            "-m",
            "code_intel.cli",
            "setup",
            "--repo",
            str(work),
            "--db",
            str(gdb),
            "--agents",
            "claude",
            "--grep-hook",
            "--no-mcp",
            "--python",
            py,
        ],
        cwd=str(side),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if p.returncode != 0:
        raise RuntimeError(f"code-intel setup --grep-hook failed (exit {p.returncode}): {(p.stderr or p.stdout)[-400:]}")
    settings = work / ".claude" / "settings.local.json"
    cmds = [
        h.get("command", "") for g in json.loads(settings.read_text()).get("hooks", {}).get("PostToolUse", []) for h in g.get("hooks", [])
    ]
    if not any("grep_hook.py" in c for c in cmds):
        raise RuntimeError(f"code-intel setup wrote no Grep hook into {settings}")
    if (work / ".mcp.json").exists() or ((work / "CLAUDE.md").exists() and "code-intel:start" in (work / "CLAUDE.md").read_text()):
        raise RuntimeError("setup --no-mcp touched the MCP config or the rules")
    return {"hook_setup_output": p.stdout[-600:], "hook_command_sha": hashlib.sha256("\n".join(cmds).encode()).hexdigest()[:12]}


def hook_stats(log: Path) -> dict:
    """What the hook logged in one run (CODE_INTEL_HOOK_LOG): calls, latency, added characters."""
    rows = []
    if log.exists():
        for ln in log.read_text().splitlines():
            try:
                rows.append(json.loads(ln))
            except json.JSONDecodeError:
                pass
    ms = sorted(r.get("ms", 0.0) for r in rows)
    return {
        "hook_calls": len(rows),
        "hook_annotated": sum(1 for r in rows if r.get("chars")),
        "hook_chars": sum(int(r.get("chars", 0)) for r in rows),
        "hook_ms_p50": ms[len(ms) // 2] if ms else None,
        "hook_ms_max": ms[-1] if ms else None,
        "hook_failures": sum(1 for r in rows if r.get("error")),
    }


def hook_problem(arm: str, row: dict) -> str:
    """A G run that used Grep but whose hook never ran is an arm-A run: never score it as G."""
    if arm not in HOOK_ARMS or not row.get("has_init"):
        return ""
    greps = (row.get("tool_calls") or {}).get("Grep", 0)
    fired = (row.get("hook_events") or {}).get("PostToolUse", 0) or row.get("hook_calls", 0)
    if greps and not fired:
        return f"Grep hook never ran ({greps} Grep call(s), no PostToolUse hook event, empty hook log)"
    return ""


def mcp_problem(arm: str, parsed: dict) -> str:
    """A B/C/P run whose MCP server did not connect is an arm-A run with a bigger prompt: it must never be scored
    as B/C/P. Returns the reason, or '' when the run is valid. Codex starts a server at its first call, so a Codex
    run that never called it reports 'unknown', which stands (the sanity gate checks that the server answers)."""
    if arm not in MCP_ARMS or not parsed.get("has_init"):
        return ""
    status = (parsed.get("mcp_status") or {}).get(MCP_SERVER_NAME)
    if status not in (("connected", "unknown") if parsed.get("mcp_lazy") else ("connected",)):
        why = f": {parsed['mcp_error']}" if parsed.get("mcp_error") else ""  # e.g. Codex cancelled the call
        return f"MCP server {MCP_SERVER_NAME!r} status {status!r} (expected 'connected'){why}"
    return ""


def run_problem(arm: str, parsed: dict, row: dict) -> str:
    """Why a run is not a valid run of its arm ('' when it is): such a run is a harness error, never scored."""
    return (
        mcp_problem(arm, parsed)
        or hook_problem(arm, row)
        or skill_problem(arm, row)
        or pipeline_problem(arm, parsed)
        or row.get("plan_error", "")  # DP without its plan is not DP (resolve.py)
        or output_problem(parsed, row)
    )


def arm_candidates(path: str, arms: list[str], tasks: list[dict]) -> dict[str, list[str]]:
    """Arm DR's candidates, checked before any run: every task must have its list ({} when no arm needs one)."""
    if not set(arms) & set(CANDIDATE_ARMS):
        return {}
    if not path:
        raise SystemExit(f"arms {', '.join(CANDIDATE_ARMS)} need --candidates")
    cands = load_candidates(Path(path))
    missing = [t["id"] for t in tasks if t["id"] not in cands]
    if missing:
        raise SystemExit(f"--candidates has no list for {len(missing)} task(s): {missing[:5]}")
    return cands


def run_env(args: argparse.Namespace, arm: str, work: Path, side: Path, seed: int, py: str) -> dict[str, str]:
    """The agent's environment: the caller's, with the agent's context isolation (unless --isolation none), the seed,
    no nested-session marker, the hook's log for G, and the install under test first on PATH where the arm calls
    `code-intel …` (skills, pipelines)."""
    env = dict(os.environ)
    if args.isolation != "none":
        env.update(AGENTS[args.agent].env(arm, work))
    env["AGENT_AB_SEED"] = str(seed)
    env.pop("CLAUDECODE", None)  # not a nested session
    if arm in HOOK_ARMS:
        env["CODE_INTEL_HOOK_LOG"] = str(side / "hook.log")
    if arm in LINKED_GRAPH_ARMS:
        env["PATH"] = str(Path(py).parent) + os.pathsep + env.get("PATH", "")
    return env


def output_problem(parsed: dict, row: dict) -> str:
    """A run that exited 0 without the agent's closing result event lost the end of its transcript, so what it
    answered is unknown: a harness error, not a miss. Claude Code drops its output's end when the reader of a pipe
    falls 30 s behind (a8-d: Opus go-jira-584 seed 2, 241 s; run_agent now writes to a file). A timeout (-9) stays a
    miss: the arm ran out of time."""
    if row.get("exit_code") == 0 and parsed.get("has_result_event") is False:
        return "the agent exited 0 but its transcript has no result event: the end of its output was lost"
    return ""


def run_agent(argv: list[str], cwd: Path, env: dict, timeout: float, raw_dir: Path, tag: str) -> tuple[int, str, str]:
    """Run the agent with stdout and stderr going straight to ``raw/<tag>.jsonl`` and ``.stderr``: a file never makes
    the agent wait, where a pipe whose reader fell 30 s behind made Claude Code drop its output's end. Returns the exit
    code (-9 on timeout), stdout and stderr (ending in TIMEOUT_MARK on timeout); an empty .stderr is not kept."""
    out_p, err_p = raw_dir / f"{tag}.jsonl", raw_dir / f"{tag}.stderr"
    timed_out = False
    with out_p.open("w") as out, err_p.open("w") as err:
        try:
            rc = subprocess.run(argv, cwd=str(cwd), env=env, stdout=out, stderr=err, timeout=timeout, stdin=subprocess.DEVNULL).returncode
        except subprocess.TimeoutExpired:
            rc, timed_out = -9, True
    stderr = err_p.read_text() + (TIMEOUT_MARK if timed_out else "")
    if stderr:
        err_p.write_text(stderr)
    else:
        err_p.unlink()
    return rc, out_p.read_text(), stderr


def prepare_arm(args: argparse.Namespace, arm: str, repo: str, work: Path, side: Path, ctx: dict) -> tuple[Path, dict]:
    """Give the work dir what the arm adds (a graph copy, setup's files, a hook) and return the MCP config the agent
    gets and a summary of the set-up."""
    db_copy = None
    if arm in GRAPH_COPY_ARMS:
        gsrc = ctx["graphs"][repo]
        db_copy = side / "graph" / gsrc.name
        shutil.copytree(gsrc.parent, side / "graph", ignore=shutil.ignore_patterns("build.log", ".complete"))
    setup_info: dict[str, Any] = {}
    cfg: Path | None = None
    if arm in HOOK_ARMS:
        setup_info = apply_hook_setup(ctx["py"], work, ctx["graphs"][repo], side)
    elif arm in SKILL_ARMS:
        assert db_copy is not None
        cfg, setup_info = apply_skills_setup(ctx["py"], work, arm, db_copy, side)
    elif arm in PIPELINE_ARMS:  # where a user's `code-intel build` leaves the graph, and the CLI looks by default
        assert db_copy is not None
        (work / ".code-intel").symlink_to(db_copy.parent, target_is_directory=True)
    elif arm in SETUP_ARMS:
        # `code-intel setup` exactly as a user runs it in their checkout: it writes the agent's MCP server entry and
        # the managed rules block. The run then uses the server entry setup wrote (no harness-made config).
        assert db_copy is not None
        cfg, setup_info = apply_setup(ctx["py"], work, db_copy, side, args.agent)
    if cfg is None:  # arms without a setup-written server entry get the harness's (empty for A, G, KC, D)
        cfg = side / "mcp.json"
        cfg.write_text(json.dumps(mcp_config(arm, ctx["py"], db_copy, ctx.get("specs"))))
    return cfg, setup_info


def check_resolve(args: argparse.Namespace, arms: list[str]) -> None:
    """R7 arms only: --resolve needs arms with the agent's default tools (the edit tools join them), and DP's plan
    evidence exists only under --resolve (DP without it would silently be arm D)."""
    if getattr(args, "resolve", False) and set(arms) - set(DEFAULT_TOOL_ARMS):
        raise SystemExit(f"--resolve runs arms {', '.join(DEFAULT_TOOL_ARMS)} only, not {sorted(set(arms) - set(DEFAULT_TOOL_ARMS))}")
    if set(arms) & set(PLAN_ARMS) and not getattr(args, "resolve", False):
        raise SystemExit("arm DP (D + code-intel plan) runs with --resolve only")


def check_arm_support(args: argparse.Namespace, arms: list[str], ci_root: Path, ci_ver: str) -> None:
    """Refuse an arm the code-intel under test cannot run; for the skill arms, find the bundled skills to switch off."""
    check_resolve(args, arms)
    lacking = [a for a in arms if a in ARM_NEEDS and not (ci_root / "code_intel" / ARM_NEEDS[a][0]).exists()]
    if lacking:
        raise SystemExit(f"arm {lacking[0]} needs {ARM_NEEDS[lacking[0]][1]}, which code-intel {ci_ver} does not have")
    if set(arms) & set(SKILL_ARMS) and args.isolation == "settings":
        probed = probe_bundled_skills(args.claude_bin) if not args.dry_run else []
        named = [s.strip() for s in args.skills_off.split(",") if s.strip()]
        args.bundled_skills = sorted(set(probed) | set(named))
        print(f"[prep] skill arms: {len(args.bundled_skills)} skills switched off ({len(probed)} probed, {len(named)} named)", flush=True)


def run_one(args: argparse.Namespace, task: dict, arm: str, seed: int, ctx: dict) -> dict:
    fx = ctx["fixtures"][task["repo"]]
    export: Path = ctx["exports"][task["repo"]]
    raw_dir = Path(args.out) / "raw"
    tag = f"{task['id']}__{arm}__s{seed}"
    base = Path(tempfile.mkdtemp(prefix="ab-"))
    # a per-commit fixture (django-19fc637) still runs in a folder named like the project, as a real checkout would
    work = base / (fx.get("dir") or Path(task["repo"]).name.replace("@", "-"))
    side = Path(tempfile.mkdtemp(prefix="ab-side-"))  # MCP config + graph copy, outside the work dir
    try:
        shutil.copytree(export, work, ignore=shutil.ignore_patterns(".complete"))
        cfg, setup_info = prepare_arm(args, arm, task["repo"], work, side, ctx)
        hooks = Hooks(getattr(args, "resolve", False) and not args.dry_run)  # a dry run plans nothing
        pre = hooks.before(arm, task, work, side, ctx["graphs"].get(task["repo"]), ctx["py"], ctx["sources"].get(task["repo"]))
        prompt = build_prompt(task, fx) + pre.get("evidence", "") + candidate_note(arm, task["id"], ctx["candidates"])
        agent = AGENTS[args.agent]
        argv = agent.command(args, arm, prompt, work, side, cfg)
        if args.dry_run:
            print(f"[dry] {tag}: cwd={work}\n      " + " ".join(_shq(a) for a in argv), flush=True)
            return {}
        env = run_env(args, arm, work, side, seed, ctx["py"])
        raw_dir.mkdir(parents=True, exist_ok=True)
        t0 = time.time()
        rc, stdout, stderr = run_agent(argv, work, env, args.timeout, raw_dir, tag)
        wall = time.time() - t0
        resolved = hooks.after(work, raw_dir / f"{tag}.patch", pre)
        parsed = agent.read(args, stdout, stderr, side)
        answer, how = extract_answer(parsed["final_text"])
        scored = score_answer(task, answer, ctx["files"][task["repo"]])
        final_text = parsed.pop("final_text")
        row = {
            "task_id": task["id"],
            "class": task["class"],
            "tier": task.get("tier", "hard"),
            "repo": task["repo"],
            "language": task.get("language"),
            "strata": task.get("strata") or [],  # A11 / A16 report groups
            "arm": arm,
            "seed": seed,
            "agent": args.agent,
            "agent_version": ctx.get("agent_version"),
            "model": args.model,
            "model_cutoffs": model_cutoffs(args.model, parsed.get("model_reported"), *parsed.get("models_used", [])),
            "ci_version": ctx["ci_ver"],
            "subject_sha": fx["sha"],
            "exit_code": rc,
            "wall_s": round(wall + pre.get("plan_s", 0.0), 2),  # A15: planning time counts
            "answer": answer,
            "answer_parse": how,
            "answer_ok": answer is not None,
            **scored,
            **parsed,
            "final_text_tail": final_text[-1500:] if final_text else "",
            "workdir_name": work.name,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            **setup_info,
            **resolved,
        }
        if task.get("sanity_tool"):
            row["sanity_tool"] = task["sanity_tool"]
        if arm in HOOK_ARMS:
            row.update(hook_stats(side / "hook.log"))
        problem = run_problem(arm, parsed, row)
        if problem:
            row["harness_error"] = problem
        return row
    finally:
        if not args.keep_workdirs:
            shutil.rmtree(base, ignore_errors=True)
            shutil.rmtree(side, ignore_errors=True)


def _claude_cmd(args: argparse.Namespace, arm: str, prompt: str, work: Path, side: Path, cfg: Path) -> list[str]:
    return claude_argv(args, arm, prompt, cfg, work)


def _claude_read(args: argparse.Namespace, stdout: str, stderr: str, side: Path) -> dict:
    return parse_stream(stdout.splitlines())


def _codex_cmd(args: argparse.Namespace, arm: str, prompt: str, work: Path, side: Path, cfg: Path) -> list[str]:
    servers = server_overrides(cfg) if cfg.suffix == ".toml" else []  # only DS's setup writes a Codex config
    sandbox = "workspace-write" if getattr(args, "resolve", False) else "read-only"  # R7: the agent edits
    return codex_argv(
        args.codex_bin, args.model, prompt, work, side / "last_message.txt", servers, args.effort, sandbox, arm in RULES_FILE_ARMS
    )


def _codex_env(arm: str, work: Path) -> dict[str, str]:
    return {"GIT_CEILING_DIRECTORIES": str(work.resolve().parent)}  # its own git and its project-root search stop at the work dir


def _no_env(arm: str, work: Path) -> dict[str, str]:
    return {}


def _codex_read(args: argparse.Namespace, stdout: str, stderr: str, side: Path) -> dict:
    last = side / "last_message.txt"
    price = load_prices().get(args.model)
    return parse_codex(stdout, stderr, last.read_text() if last.exists() else None, price)


def _pipeline_cmd(args: argparse.Namespace, arm: str, prompt: str, work: Path, side: Path, cfg: Path) -> list[str]:
    (side / "prompt.txt").write_text(prompt)
    return pipeline_argv(args.pipeline_bin, arm, args.model, work, side / "prompt.txt", side / "answer.json")


def _pipeline_read(args: argparse.Namespace, stdout: str, stderr: str, side: Path) -> dict:
    timed_out = stderr.endswith(TIMEOUT_MARK)
    doc, problem = read_answer(side / "answer.json")
    model = (doc.get("usage") or {}).get("model") or args.model
    return parse_pipeline(doc, "" if timed_out else problem, load_prices().get(model), timed_out)


class Agent(NamedTuple):
    """How one agent CLI is run and read back. Everything else about a run (work dir, graph, setup, prompt,
    scoring) is the same for every agent."""

    bin_arg: str  # the argparse attribute that names its binary
    command: Callable[[argparse.Namespace, str, str, Path, Path, Path], list[str]]
    read: Callable[[argparse.Namespace, str, str, Path], dict]
    env: Callable[[str, Path], dict[str, str]]  # what the run's environment adds (unless --isolation none)


AGENTS = {
    "claude": Agent("claude_bin", _claude_cmd, _claude_read, claude_env),
    "codex": Agent("codex_bin", _codex_cmd, _codex_read, _codex_env),
    "pipeline": Agent("pipeline_bin", _pipeline_cmd, _pipeline_read, _no_env),
}


def load_prices(path: Path = HERE / "prices.yaml") -> dict[str, dict]:
    """List prices per million tokens by model, each with its source; a model without one gets no $ (never a guess).
    Claude Code reports its own list-price cost per run; Codex reports tokens only."""
    return (yaml.safe_load(path.read_text()) or {}).get("models") or {}


def load_cutoffs(path: Path = HERE / "cutoffs.yaml") -> dict[str, dict]:
    """Training-data cutoffs by model, each with its public source (BEAT_SOTA A6 / A20(c))."""
    return (yaml.safe_load(path.read_text()) or {}).get("models") or {}


def model_cutoffs(*models: str | None) -> dict[str, str | None]:
    """Each model a run used -> its sourced training cutoff, or None: unknown, so the run is never contamination-safe."""
    table = load_cutoffs()
    cut = {m: (table.get(m) or {}).get("cutoff") for m in models if m and m != "none"}
    return {m: str(c) if c else None for m, c in cut.items()}  # str: YAML reads an unquoted 2026-03-01 as a date


def agent_version(binary: str) -> str:
    p = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=60, check=False)
    lines = [ln for ln in (p.stdout or p.stderr).splitlines() if ln.strip() and not ln.startswith("WARNING")]
    return lines[0].strip() if lines else f"? (exit {p.returncode})"


def _shq(a: str) -> str:
    if a and all(c.isalnum() or c in "-_./=:,@" for c in a):
        return a
    return "'" + a.replace("'", "'\\''") + "'"


# --------------------------------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tasks", nargs="*", default=[str(HERE / "tasks" / "*.yaml")], help="task yaml globs")
    ap.add_argument("--task-ids", default="", help="comma list of task ids to keep")
    ap.add_argument("--smoke", action="store_true", help="only tasks marked smoke: true")
    ap.add_argument("--classes", default="", help="comma list of task classes to keep")
    ap.add_argument(
        "--skills-off",
        default="",
        help="K/KC: more skills to switch off, comma list: ones the offline probe cannot see (listed only in "
        "a signed-in session); any other skill outside the pack still voids a run",
    )
    ap.add_argument(
        "--arms",
        default="A,B",
        help="comma list from A,B,C,P,S,G,K,KC,D,DS,DR (S, DS: `code-intel setup`; K: S + `setup --skills`; KC: A + the "
        "skill pack only; DR: D + --candidates' ranked list)",
    )
    ap.add_argument(
        "--agent",
        choices=sorted(AGENTS),
        default="claude",
        help="claude: Claude Code headless; codex: Codex CLI `codex exec` (arms D, DS); "
        "pipeline: a retrieval pipeline (arms R, RL: BEAT_SOTA A8 arm 3, A10 arm 5)",
    )
    ap.add_argument("--seeds", type=int, default=1, help="repeats per (task, arm)")
    ap.add_argument("--model", default="claude-sonnet-5-5")
    ap.add_argument("--effort", default="", help="optional --effort level passed to claude")
    ap.add_argument("--max-turns", type=int, default=40)
    ap.add_argument("--max-budget-usd", type=float, default=0.0, help="optional per-run budget cap")
    ap.add_argument("--candidates", default="", help="arm DR: the ranked candidates file (candidates.py) of the tasks")
    ap.add_argument(
        "--batch-budget-usd",
        type=float,
        default=0.0,
        help="stop starting new runs once the batch has spent this much (sum of reported cost)",
    )
    ap.add_argument("--timeout", type=int, default=900, help="seconds per run")
    ap.add_argument("--jobs", type=int, default=1, help="runs in parallel")
    ap.add_argument("--out", required=True, help="batch output dir")
    ap.add_argument("--fixtures", default=None, help="fixtures yaml (default: fixtures.yaml next to this file)")
    ap.add_argument("--cache", default=str(Path.home() / ".cache" / "code-intel-agent-ab"))
    ap.add_argument("--local-src", action="append", default=[], help="NAME=PATH: clone fixture NAME from a local repo")
    ap.add_argument("--ci-python", default=None, help="python of the code-intel install under test")
    ap.add_argument(
        "--ci-ref",
        default=None,
        help="SRC@SHA: serve and build with code-intel at that commit instead of this checkout "
        "(SRC = a local git repo or a URL; e.g. the base d5d1d2c, or another lane's sha)",
    )
    ap.add_argument("--rebuild-graphs", action="store_true")
    ap.add_argument(
        "--isolation",
        choices=["settings", "bare", "none"],
        default="settings",
        help="settings: skip user settings/hooks/plugins/skills (default); bare: claude --bare "
        "(needs ANTHROPIC_API_KEY); none: the caller's full config",
    )
    ap.add_argument("--claude-bin", default="claude")
    ap.add_argument("--codex-bin", default="codex")
    ap.add_argument("--pipeline-bin", default="", help="--agent pipeline: the retrieval pipeline (pipeline_agent.py)")
    ap.add_argument(
        "--tool-search",
        action="store_true",
        help="allow ToolSearch, so MCP tools are deferred and loaded on demand (Claude Code's default); "
        "off: every MCP schema is in the prompt from turn 1",
    )
    ap.add_argument("--skip-preflight", action="store_true", help="do not test-start the MCP server per repo")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="re-run jobs already in results.jsonl")
    ap.add_argument("--keep-workdirs", action="store_true")
    ap.add_argument(
        "--resolve",
        action="store_true",
        help="R7: the agent fixes the issue (edits allowed) and the "
        "run keeps its patch; arm DP adds one `code-intel plan` to the prompt (see resolve.py)",
    )
    args = ap.parse_args(argv)

    agent = AGENTS[args.agent]
    binary = getattr(args, agent.bin_arg)
    if os.sep in binary:  # runs start in the work dir, so a relative path must be made absolute
        setattr(args, agent.bin_arg, str(Path(binary).resolve()))
    arms = [a.strip().upper() for a in args.arms.split(",") if a.strip()]
    bad = [a for a in arms if a not in AGENT_ARMS[args.agent]]
    if bad:
        raise SystemExit(f"arms {bad} are not arms of agent {args.agent} ({', '.join(AGENT_ARMS[args.agent])})")
    tasks = load_tasks(args.tasks)
    if args.smoke:
        tasks = [t for t in tasks if t.get("smoke")]
    if args.task_ids:
        keep = {x.strip() for x in args.task_ids.split(",")}
        tasks = [t for t in tasks if t["id"] in keep]
    if args.classes:
        keep = {x.strip() for x in args.classes.split(",")}
        tasks = [t for t in tasks if t["class"] in keep]
    if not tasks:
        raise SystemExit("no tasks selected")

    fixtures = load_fixtures(args.fixtures)
    cache = Path(args.cache).expanduser()
    local = dict(x.split("=", 1) for x in args.local_src)
    need_graph = bool(set(arms) & {*MCP_ARMS, *HOOK_ARMS, *GRAPH_COPY_ARMS})  # P copies the real server's surface
    need_py = need_graph
    if args.ci_ref:  # serve (and build with) another code-intel commit, e.g. the base d5d1d2c or another lane's sha
        ci_root, ci_ver = ensure_ci_ref(cache, args.ci_ref)
        py = ci_python(ci_root, None)
    else:
        ci_root, ci_ver = REPO_ROOT, code_intel_version(REPO_ROOT)
        py = ci_python(REPO_ROOT, args.ci_python) if need_py else sys.executable
    check_arm_support(args, arms, ci_root, ci_ver)

    exports, graphs, files, sources = {}, {}, {}, {}
    # DP's plan runs in the subject's checkout, at the graph's commit: it keeps every ancestor (and nothing newer);
    # the agent still edits a copy of the export
    ancestry = plan_reads_history(args, arms)
    for name in sorted({t["repo"] for t in tasks}):
        fx = fixtures[name]
        src = sources[name] = ensure_source(cache, name, fx, local, ancestry)
        exports[name] = ensure_export(cache, name, fx, src)
        files[name] = repo_files(exports[name])
        if need_graph:
            langs = {t["language"] for t in tasks if t["repo"] == name and t.get("language")}
            graphs[name] = prepare_graph(args, arms, (cache, name, fx, src), py, ci_ver, exports[name], langs)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    specs = None
    if "P" in arms:
        specs = out / "placebo_specs.json"
        if not specs.exists():
            gdb = next(iter(graphs.values()))
            tmpg = Path(tempfile.mkdtemp(prefix="ab-spec-"))
            shutil.copytree(gdb.parent, tmpg / "g", ignore=shutil.ignore_patterns("build.log", ".complete"))
            subprocess.run(
                [py, str(HERE / "placebo_server.py"), "--dump", "--db", str(tmpg / "g" / gdb.name), "--specs", str(specs), "--python", py],
                check=True,
                capture_output=True,
                cwd=str(tmpg),
            )
            shutil.rmtree(tmpg, ignore_errors=True)
    res_path = out / "results.jsonl"
    done = set()
    if res_path.exists() and not args.force:
        for ln in res_path.read_text().splitlines():
            try:
                r = json.loads(ln)
                if not r.get("harness_error"):
                    done.add((r["task_id"], r["arm"], r["seed"]))
            except (json.JSONDecodeError, KeyError):
                pass
    # a task may name the arms it is for (the sanity tasks: MCP-forcing ones for B/C/P/S, the Grep one for A/G)
    jobs = [
        (t, a, s)
        for s in range(1, args.seeds + 1)
        for t in tasks
        for a in arms
        if (t["id"], a, s) not in done and (not t.get("arms") or a in t["arms"])
    ]
    version = agent_version(getattr(args, agent.bin_arg))
    batch = {
        "agent": args.agent,
        "agent_version": version,
        "price": load_prices().get(args.model),
        "model": args.model,
        "ci_version": ci_ver,
        "arms": arms,
        "seeds": args.seeds,
        "max_turns": args.max_turns,
        "isolation": args.isolation,
        "tool_search": args.tool_search,
        "tasks": [t["id"] for t in tasks],
        "n_jobs_pending": len(jobs),
        "steering_note_sha": hashlib.sha256(STEERING_NOTE.encode()).hexdigest()[:12],
        "prompt_template_sha": hashlib.sha256(PROMPT_TEMPLATE.encode()).hexdigest()[:12],
        "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    if not args.dry_run:
        (out / "batch.json").write_text(json.dumps(batch, indent=2))
    print(
        f"[run] {len(jobs)} runs ({len(done)} already done): {len(tasks)} tasks × arms {arms} × {args.seeds} seeds, "
        f"model {args.model}, code-intel {ci_ver}",
        flush=True,
    )

    ctx = {
        "fixtures": fixtures,
        "exports": exports,
        "sources": sources,
        "graphs": graphs,
        "files": files,
        "py": py,
        "ci_ver": ci_ver,
        "specs": specs,
        "agent_version": version,
        "candidates": arm_candidates(args.candidates, arms, tasks),
    }
    lock = threading.Lock()
    n_done = 0
    spent = [0.0]
    if res_path.exists():
        for ln in res_path.read_text().splitlines():
            try:
                spent[0] += float(json.loads(ln).get("cost_usd") or 0.0)
            except (json.JSONDecodeError, ValueError):
                pass

    def _do(job):
        t, a, s = job
        if args.batch_budget_usd and spent[0] >= args.batch_budget_usd:
            return job, {}
        try:
            row = run_one(args, t, a, s, ctx)
        except Exception as e:  # keep the batch going; record the failure
            row = {
                "task_id": t["id"],
                "class": t["class"],
                "repo": t["repo"],
                "arm": a,
                "seed": s,
                "agent": args.agent,
                "model": args.model,
                "ci_version": ci_ver,
                "harness_error": repr(e),
            }
        return job, row

    with cf.ThreadPoolExecutor(max_workers=max(1, args.jobs)) as ex:
        for job, row in ex.map(_do, jobs) if args.jobs <= 1 else (f.result() for f in cf.as_completed([ex.submit(_do, j) for j in jobs])):
            if not row:
                continue
            with lock:
                n_done += 1
                spent[0] += float(row.get("cost_usd") or 0.0)
                with res_path.open("a") as fh:
                    fh.write(json.dumps(row) + "\n")
            t, a, s = job
            flag = "" if row.get("answer_ok") else " [no answer]"
            if row.get("harness_error"):
                flag = f" [harness error {row['harness_error'][:80]}]"
            print(
                f"[{n_done}/{len(jobs)}] {t['id']} {a} s{s}: F1 {row.get('f1')} turns {row.get('num_turns')} "
                f"tok_in {row.get('tokens', {}).get('total_in')} ci_calls {row.get('n_ci_calls')} "
                f"{row.get('wall_s')}s ${spent[0]:.2f} spent{flag}",
                flush=True,
            )
    if args.batch_budget_usd and spent[0] >= args.batch_budget_usd:
        print(
            f"[run] batch budget ${args.batch_budget_usd:.2f} reached (${spent[0]:.2f}); "
            f"{len(jobs) - n_done} runs not started. Re-run the same command to resume.",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
