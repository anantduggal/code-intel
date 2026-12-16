#!/usr/bin/env python3
"""Agent A/B runner: does a coding agent answer code questions better, cheaper or faster with code-intel?

Each task (``tasks/*.yaml``) is run under one or more arms with Claude Code headless
(``claude -p --output-format stream-json``):

* ``A``: grep / read only (Read, Grep, Glob, read-only Bash). No MCP server. Works without code-intel installed.
* ``B``: A + the code-intel MCP server (stdio), pointed at a graph prebuilt from the same commit.
* ``C``: B + a one-paragraph steering note that says when to use the code-intel tools (the adoption question).
* ``P``: A + a placebo MCP server with the same tool names and schemas that returns nothing useful.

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
from collections import Counter
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from score import extract_answer, score_items  # noqa: E402

REPO_ROOT = HERE.parent.parent  # the code-intel checkout under test
MCP_SERVER_NAME = "codeintel"
MCP_PREFIX = f"mcp__{MCP_SERVER_NAME}__"

READ_ONLY_BASH = [
    "ls", "cat", "head", "tail", "wc", "find", "grep", "egrep", "rg", "sed -n", "awk", "sort", "uniq", "cut",
    "tree", "file", "stat", "du", "pwd", "echo", "basename", "dirname", "realpath", "diff", "xargs grep",
]
BUILTIN_TOOLS = ["Read", "Grep", "Glob", "Bash"]
ALL_ARMS = ("A", "B", "C", "P", "S", "G")
MCP_ARMS = ("B", "C", "P", "S")  # arms that have an MCP server
REAL_SERVER_ARMS = ("B", "C", "S")  # arms that serve the real graph
# G: arm A's tools, plus the code-intel Grep hook (`code-intel setup --grep-hook --no-mcp`). No MCP server: the
# graph reaches the agent only through annotations on its own Grep results.
HOOK_ARMS = ("G",)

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


def ensure_source(cache: Path, name: str, fx: dict, local: dict[str, str]) -> Path:
    """A git checkout of the fixture at its sha, under ``cache/src`` (the graph is built from it)."""
    dest = cache / "src" / f"{name}@{fx['sha'][:7]}"
    if (dest / ".git").exists():
        if _git("rev-parse", "HEAD", cwd=dest) == fx["sha"]:
            return dest
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = local.get(name) or fx["url"]
    tmp = dest.with_name(dest.name + ".part")
    if tmp.exists():
        shutil.rmtree(tmp)
    print(f"[prep] fetch {name} from {src} at {fx['sha'][:10]}", flush=True)
    if Path(src).exists():  # a local clone: cheap full clone
        _git("clone", "--quiet", "--no-checkout", src, str(tmp))
        _git("checkout", "--quiet", fx["sha"], cwd=tmp)
    else:  # remote: shallow fetch of just that commit (GitHub serves any reachable sha)
        tmp.mkdir(parents=True)
        _git("init", "--quiet", cwd=tmp)
        _git("remote", "add", "origin", src, cwd=tmp)
        _git("fetch", "--quiet", "--depth", "1", "origin", fx["sha"], cwd=tmp)
        _git("checkout", "--quiet", "FETCH_HEAD", cwd=tmp)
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
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no", "--", "code_intel", "pipeline",
                                "search"], cwd=ci_root, capture_output=True, text=True).stdout.strip()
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
    packages the lock does not name (a dev overlay's pytest), so a sync never removes a tool someone is using."""
    if explicit:
        return explicit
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
        flags = cfg["args"][:cfg["args"].index("-m")]
        where = subprocess.run([cfg["command"], *flags, "-c", "import code_intel; print(code_intel.__file__)"],
                               cwd=str(work), capture_output=True, text=True, timeout=timeout)
        loaded = Path(where.stdout.strip() or "/nonexistent").resolve()
        if where.returncode != 0 or work.resolve() in loaded.parents:
            return f"the server would import code_intel from {loaded} (expected the install under test)"
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                           "clientInfo": {"name": "agent-ab-preflight", "version": "0"}}}
        try:
            p = subprocess.run([cfg["command"], *cfg["args"]], cwd=str(work), input=json.dumps(init) + "\n",
                               capture_output=True, text=True, timeout=timeout,
                               env={**os.environ, **cfg.get("env", {})})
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


def ensure_graph(cache: Path, name: str, fx: dict, src: Path, py: str, ci_ver: str, rebuild: bool) -> Path:
    """Build (once per subject sha × code-intel version) the graph the B/C arms serve."""
    gdir = cache / "graphs" / f"{name}@{fx['sha'][:7]}__ci-{ci_ver}"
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
        r = subprocess.run([py, "-m", "code_intel.cli", "build", "--repo", str(src), "--db", str(db)],
                           cwd=str(gdir), stdout=fh, stderr=subprocess.STDOUT)
    if r.returncode != 0:
        raise SystemExit(f"graph build failed for {name}; see {log}")
    (gdir / ".complete").write_text(json.dumps({"ci": ci_ver, "sha": fx["sha"], "build_s": round(time.time() - t0, 1)}))
    return db


def ensure_hook_index(py: str, gdb: Path, export: Path) -> Path:
    """Arm G: the grep-hook index of a cached graph, built once (from the export, whose file stats every work dir
    keeps: copytree copies mtimes)."""
    idx = gdb.parent / "grep_hook.sqlite"
    pk = gdb.parent / "graph.pickle"
    if idx.exists() and pk.exists() and idx.stat().st_mtime_ns >= pk.stat().st_mtime_ns:
        return idx
    r = subprocess.run([py, "-P", "-m", "code_intel.agent.grep_index", "--db", str(gdb), "--repo", str(export),
                        "--out", str(idx), "--python", py], capture_output=True, text=True, cwd=str(gdb.parent),
                       check=False)
    if r.returncode != 0:
        raise SystemExit(f"[prep] grep-hook index failed for {gdb.parent.name}: {(r.stderr or r.stdout)[-400:]}")
    print(f"[prep] grep-hook index {gdb.parent.name}: {r.stdout.strip().splitlines()[-1]}", flush=True)
    return idx


# --------------------------------------------------------------------------------------------- one run


RANKED_K = 10  # impact tasks are graded at a fixed k (F1@k); unranked set-F1 shows false drops on longer lists
RANKED_NOTE = ("Rank the list: the most directly affected first (direct callers before indirect ones). List all "
               "you find; only the first {k} items are scored.")


def task_k(task: dict) -> int | None:
    sc = task.get("scoring") or {}
    if sc.get("metric") == "set_f1":
        return None
    if sc.get("metric") == "f1_at_k" or task["class"] == "impact":
        return int(sc.get("k", RANKED_K))
    return None


def build_prompt(task: dict, fx: dict) -> str:
    return PROMPT_TEMPLATE.format(
        describe=fx["describe"],
        question=task["question"].strip(),
        answer_spec=(task.get("answer_spec") or DEFAULT_ANSWER_SPEC).strip()
        + ("\n" + RANKED_NOTE.format(k=task_k(task)) if task_k(task) else ""),
    )


def mcp_config(arm: str, py: str, db_copy: Path | None, specs: Path | None = None) -> dict:
    if arm in ("B", "C"):
        return {"mcpServers": {MCP_SERVER_NAME: {"type": "stdio", "command": py,
                                                  # -P: the server starts in the subject checkout; without it
                                                  # `python -m` puts that cwd first on sys.path, so a subject that
                                                  # has its own code_intel/ (or rich/, click/, ...) package shadows
                                                  # the install under test (full1: every code-intel B/C run failed)
                                                  "args": ["-P", "-m", "code_intel.mcp.server", "--db", str(db_copy)],
                                                  "env": {"PYTHONUNBUFFERED": "1"}}}}
    if arm == "P":
        return {"mcpServers": {MCP_SERVER_NAME: {"type": "stdio", "command": py,
                                                  "args": [str(HERE / "placebo_server.py"), "--specs", str(specs)],
                                                  "env": {"PYTHONUNBUFFERED": "1"}}}}
    return {"mcpServers": {}}


def claude_argv(args: argparse.Namespace, arm: str, prompt: str, mcp_cfg_path: Path) -> list[str]:
    tools = list(BUILTIN_TOOLS)
    allowed = list(BUILTIN_TOOLS[:3]) + [f"Bash({c}:*)" for c in READ_ONLY_BASH]
    if arm in MCP_ARMS:
        allowed.append(f"mcp__{MCP_SERVER_NAME}")
    if getattr(args, "tool_search", False):
        # Claude Code's default: MCP tool schemas are deferred behind ToolSearch and loaded on demand. Without
        # ToolSearch in --tools, tool search is off and every MCP schema is in the prompt from turn 1 (debug log:
        # "Tool search disabled: ToolSearchTool is not available", "0/0 deferred tools").
        tools.append("ToolSearch")
        allowed.append("ToolSearch")
    argv = [
        args.claude_bin, "-p", prompt,
        "--output-format", "stream-json", "--verbose",
        "--model", args.model,
        "--max-turns", str(args.max_turns),
        "--strict-mcp-config", "--mcp-config", str(mcp_cfg_path),
        "--tools", ",".join(tools),
        "--allowedTools", ",".join(allowed),
        "--permission-mode", "dontAsk",
        "--no-session-persistence",
    ]
    if args.isolation == "settings":
        argv += ["--setting-sources", "project,local", "--disable-slash-commands"]
    elif args.isolation == "bare":
        argv += ["--bare"]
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
                req_in = sum(int(u.get(k, 0) or 0) for k in ("input_tokens", "cache_creation_input_tokens",
                                                              "cache_read_input_tokens"))
                per_request_in.append(req_in)
                for k, v in u.items():
                    if isinstance(v, (int, float)):
                        usage_sum[k] += v
            texts = []
            for blk in msg.get("content") or []:
                if blk.get("type") == "tool_use":
                    name = blk.get("name", "?")
                    tool_calls[name] += 1
                    if name.startswith(MCP_PREFIX):
                        ci_seq.append(name[len(MCP_PREFIX):])
                        if blk.get("id"):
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
    ci_tools_listed = sorted(t[len(MCP_PREFIX):] for t in (init.get("tools") or []) if t.startswith(MCP_PREFIX))
    return {
        "final_text": final_text,
        "result_subtype": result.get("subtype"),
        "is_error": bool(result.get("is_error")) if result else True,
        "num_turns": result.get("num_turns", assistant_msgs),
        "duration_ms": result.get("duration_ms"),
        "duration_api_ms": result.get("duration_api_ms"),
        "cost_usd": result.get("total_cost_usd"),
        "tokens": {"input": inp, "cache_creation": cc, "cache_read": cr, "output": out,
                   "total_in": inp + cc + cr, "total": inp + cc + cr + out},
        "first_turn_in": per_request_in[0] if per_request_in else 0,
        "n_requests": len(per_request_in),
        "per_request_in": per_request_in,
        "tool_calls": dict(tool_calls),
        "n_tool_calls": sum(tool_calls.values()),
        "n_ci_calls": len(ci_seq),
        "ci_sequence": ci_seq,
        "used_ci": bool(ci_seq),
        "tool_errors": tool_errors,
        "ci_errors": ci_errors,
        "mcp_status": mcp_status,
        "ci_tools_listed": ci_tools_listed,
        "model_reported": init.get("model"),
        "has_init": bool(init),
        "has_result_event": bool(result),
        "hook_events": dict(hook_events),
        "hook_errors": hook_errors,
        "hook_ctx_chars": hook_ctx_chars,
    }


def apply_setup(py: str, work: Path, db_copy: Path, side: Path) -> tuple[Path, dict]:
    """Arm S: run `code-intel setup --agents claude` in the work dir; return the .mcp.json it wrote and a summary."""
    p = subprocess.run([py, "-P", "-m", "code_intel.cli", "setup", "--repo", str(work), "--db", str(db_copy),
                        "--agents", "claude", "--python", py], cwd=str(side), capture_output=True, text=True,
                       timeout=300)
    if p.returncode != 0:
        raise RuntimeError(f"code-intel setup failed (exit {p.returncode}): {(p.stderr or p.stdout)[-400:]}")
    cfg = work / ".mcp.json"
    servers = json.loads(cfg.read_text()).get("mcpServers", {})
    if MCP_SERVER_NAME not in servers:
        raise RuntimeError(f"code-intel setup wrote no {MCP_SERVER_NAME!r} server: {sorted(servers)}")
    md = (work / "CLAUDE.md").read_text()
    i, j = md.find("<!-- code-intel:start -->"), md.find("<!-- code-intel:end -->")
    block = md[i:j] if i != -1 and j > i else ""
    if not block:
        raise RuntimeError("code-intel setup wrote no rules block into CLAUDE.md")
    return cfg, {"setup_rules_lines": block.count("\n") + 1,
                 "setup_rules_sha": hashlib.sha256(block.encode()).hexdigest()[:12],
                 "setup_output": p.stdout[-600:]}


def apply_hook_setup(py: str, work: Path, gdb: Path, side: Path) -> dict:
    """Arm G: `code-intel setup --grep-hook --no-mcp` in the work dir, against the cached graph (its hook index is
    prebuilt, so setup only writes .claude/settings.local.json)."""
    p = subprocess.run([py, "-P", "-m", "code_intel.cli", "setup", "--repo", str(work), "--db", str(gdb),
                        "--agents", "claude", "--grep-hook", "--no-mcp", "--python", py], cwd=str(side),
                       capture_output=True, text=True, timeout=300, check=False)
    if p.returncode != 0:
        raise RuntimeError(f"code-intel setup --grep-hook failed (exit {p.returncode}): {(p.stderr or p.stdout)[-400:]}")
    settings = work / ".claude" / "settings.local.json"
    cmds = [h.get("command", "") for g in json.loads(settings.read_text()).get("hooks", {}).get("PostToolUse", [])
            for h in g.get("hooks", [])]
    if not any("grep_hook.py" in c for c in cmds):
        raise RuntimeError(f"code-intel setup wrote no Grep hook into {settings}")
    if (work / ".mcp.json").exists() or ((work / "CLAUDE.md").exists() and "code-intel:start" in (work / "CLAUDE.md").read_text()):
        raise RuntimeError("setup --no-mcp touched the MCP config or the rules")
    return {"hook_setup_output": p.stdout[-600:],
            "hook_command_sha": hashlib.sha256("\n".join(cmds).encode()).hexdigest()[:12]}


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
    return {"hook_calls": len(rows), "hook_annotated": sum(1 for r in rows if r.get("chars")),
            "hook_chars": sum(int(r.get("chars", 0)) for r in rows),
            "hook_ms_p50": ms[len(ms) // 2] if ms else None, "hook_ms_max": ms[-1] if ms else None,
            "hook_failures": sum(1 for r in rows if r.get("error"))}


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
    as B/C/P. Returns the reason, or '' when the run is valid."""
    if arm not in MCP_ARMS or not parsed.get("has_init"):
        return ""
    status = (parsed.get("mcp_status") or {}).get(MCP_SERVER_NAME)
    if status != "connected":
        return f"MCP server {MCP_SERVER_NAME!r} status {status!r} (expected 'connected')"
    return ""


def run_one(args: argparse.Namespace, task: dict, arm: str, seed: int, ctx: dict) -> dict:
    fx = ctx["fixtures"][task["repo"]]
    export: Path = ctx["exports"][task["repo"]]
    raw_dir = Path(args.out) / "raw"
    tag = f"{task['id']}__{arm}__s{seed}"
    base = Path(tempfile.mkdtemp(prefix="ab-"))
    work = base / Path(task["repo"]).name.replace("@", "-")
    side = Path(tempfile.mkdtemp(prefix="ab-side-"))  # MCP config + graph copy, outside the work dir
    try:
        shutil.copytree(export, work, ignore=shutil.ignore_patterns(".complete"))
        db_copy = None
        if arm in REAL_SERVER_ARMS:
            gsrc = ctx["graphs"][task["repo"]]
            db_copy = side / "graph" / gsrc.name
            shutil.copytree(gsrc.parent, side / "graph", ignore=shutil.ignore_patterns("build.log", ".complete"))
        setup_info: dict[str, Any] = {}
        if arm in HOOK_ARMS:
            setup_info = apply_hook_setup(ctx["py"], work, ctx["graphs"][task["repo"]], side)
            cfg = side / "mcp.json"
            cfg.write_text(json.dumps(mcp_config(arm, ctx["py"], None)))
        elif arm == "S":
            # `code-intel setup` exactly as a user runs it in their checkout: it writes .mcp.json and the managed rules
            # block in CLAUDE.md. The run then uses the server entry setup wrote (no harness-made MCP config).
            cfg, setup_info = apply_setup(ctx["py"], work, db_copy, side)
        else:
            cfg = side / "mcp.json"
            cfg.write_text(json.dumps(mcp_config(arm, ctx["py"], db_copy, ctx.get("specs"))))
        prompt = build_prompt(task, fx)
        argv = claude_argv(args, arm, prompt, cfg)
        if args.dry_run:
            print(f"[dry] {tag}: cwd={work}\n      " + " ".join(_shq(a) for a in argv), flush=True)
            return {}
        env = dict(os.environ)
        env["AGENT_AB_SEED"] = str(seed)
        env.pop("CLAUDECODE", None)  # not a nested session
        if arm in HOOK_ARMS:
            env["CODE_INTEL_HOOK_LOG"] = str(side / "hook.log")
        t0 = time.time()
        try:
            proc = subprocess.run(argv, cwd=str(work), env=env, capture_output=True, text=True,
                                  timeout=args.timeout, stdin=subprocess.DEVNULL)
            rc, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired as e:
            rc = -9
            stdout = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
            stderr = (e.stderr.decode() if isinstance(e.stderr, bytes) else (e.stderr or "")) + "\n[timeout]"
        wall = time.time() - t0
        raw_dir.mkdir(parents=True, exist_ok=True)
        (raw_dir / f"{tag}.jsonl").write_text(stdout)
        if stderr:
            (raw_dir / f"{tag}.stderr").write_text(stderr)
        parsed = parse_stream(stdout.splitlines())
        answer, how = extract_answer(parsed["final_text"])
        k = task_k(task)
        score = score_items(answer or [], task["truth"]["items"], ctx["files"][task["repo"]], k)
        head = score["at_k"] if k else score["lenient"]
        final_text = parsed.pop("final_text")
        row = {
            "task_id": task["id"], "class": task["class"], "tier": task.get("tier", "hard"), "repo": task["repo"],
            "arm": arm, "seed": seed,
            "model": args.model, "ci_version": ctx["ci_ver"], "subject_sha": fx["sha"],
            "exit_code": rc, "wall_s": round(wall, 2),
            "answer": answer, "answer_parse": how, "answer_ok": answer is not None,
            "metric": f"f1@{k}" if k else "set_f1",
            "f1": head["f1"], "precision": head["precision"], "recall": head["recall"],
            "f1_set": score["lenient"]["f1"], "f1_strict": score["strict"]["f1"],
            "score": score, **parsed,
            "final_text_tail": final_text[-1500:] if final_text else "",
            "workdir_name": work.name, "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            **setup_info,
        }
        if task.get("sanity_tool"):
            row["sanity_tool"] = task["sanity_tool"]
        if arm in HOOK_ARMS:
            row.update(hook_stats(side / "hook.log"))
        problem = mcp_problem(arm, parsed) or hook_problem(arm, row)
        if problem:
            row["harness_error"] = problem
        return row
    finally:
        if not args.keep_workdirs:
            shutil.rmtree(base, ignore_errors=True)
            shutil.rmtree(side, ignore_errors=True)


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
    ap.add_argument("--arms", default="A,B", help="comma list from A,B,C,P,S (S: `code-intel setup` applied)")
    ap.add_argument("--seeds", type=int, default=1, help="repeats per (task, arm)")
    ap.add_argument("--model", default="claude-sonnet-5-5")
    ap.add_argument("--effort", default="", help="optional --effort level passed to claude")
    ap.add_argument("--max-turns", type=int, default=40)
    ap.add_argument("--max-budget-usd", type=float, default=0.0, help="optional per-run budget cap")
    ap.add_argument("--batch-budget-usd", type=float, default=0.0,
                    help="stop starting new runs once the batch has spent this much (sum of reported cost)")
    ap.add_argument("--timeout", type=int, default=900, help="seconds per run")
    ap.add_argument("--jobs", type=int, default=1, help="runs in parallel")
    ap.add_argument("--out", required=True, help="batch output dir")
    ap.add_argument("--fixtures", default=None, help="fixtures yaml (default: fixtures.yaml next to this file)")
    ap.add_argument("--cache", default=str(Path.home() / ".cache" / "code-intel-agent-ab"))
    ap.add_argument("--local-src", action="append", default=[], help="NAME=PATH: clone fixture NAME from a local repo")
    ap.add_argument("--ci-python", default=None, help="python of the code-intel install under test")
    ap.add_argument("--ci-ref", default=None,
                    help="SRC@SHA: serve and build with code-intel at that commit instead of this checkout "
                         "(SRC = a local git repo or a URL; e.g. the base d5d1d2c, or another lane's sha)")
    ap.add_argument("--rebuild-graphs", action="store_true")
    ap.add_argument("--isolation", choices=["settings", "bare", "none"], default="settings",
                    help="settings: skip user settings/hooks/plugins/skills (default); bare: claude --bare "
                         "(needs ANTHROPIC_API_KEY); none: the caller's full config")
    ap.add_argument("--claude-bin", default="claude")
    ap.add_argument("--tool-search", action="store_true",
                    help="allow ToolSearch, so MCP tools are deferred and loaded on demand (Claude Code's default); "
                         "off: every MCP schema is in the prompt from turn 1")
    ap.add_argument("--skip-preflight", action="store_true", help="do not test-start the MCP server per repo")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="re-run jobs already in results.jsonl")
    ap.add_argument("--keep-workdirs", action="store_true")
    args = ap.parse_args(argv)

    if os.sep in args.claude_bin:  # runs start in the work dir, so a relative path must be made absolute
        args.claude_bin = str(Path(args.claude_bin).resolve())
    arms = [a.strip().upper() for a in args.arms.split(",") if a.strip()]
    bad = [a for a in arms if a not in ALL_ARMS]
    if bad:
        raise SystemExit(f"unknown arms {bad}")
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
    need_graph = any(a in MCP_ARMS or a in HOOK_ARMS for a in arms)  # P copies the real server's tool surface
    need_py = need_graph
    if args.ci_ref:  # serve (and build with) another code-intel commit, e.g. the base d5d1d2c or another lane's sha
        ci_root, ci_ver = ensure_ci_ref(cache, args.ci_ref)
        py = ci_python(ci_root, None)
    else:
        ci_root, ci_ver = REPO_ROOT, code_intel_version(REPO_ROOT)
        py = ci_python(REPO_ROOT, args.ci_python) if need_py else sys.executable
    if "S" in arms and not (ci_root / "code_intel" / "agent" / "setup.py").exists():
        raise SystemExit(f"arm S needs `code-intel setup`, which code-intel {ci_ver} does not have")
    if "G" in arms and not (ci_root / "code_intel" / "agent" / "grep_hook.py").exists():
        raise SystemExit(f"arm G needs `code-intel setup --grep-hook`, which code-intel {ci_ver} does not have")

    exports, graphs, files = {}, {}, {}
    for name in sorted({t["repo"] for t in tasks}):
        fx = fixtures[name]
        src = ensure_source(cache, name, fx, local)
        exports[name] = ensure_export(cache, name, fx, src)
        files[name] = repo_files(exports[name])
        if need_graph:
            graphs[name] = ensure_graph(cache, name, fx, src, py, ci_ver, args.rebuild_graphs)
            if any(a in REAL_SERVER_ARMS for a in arms) and not args.dry_run and not args.skip_preflight:
                why = preflight_server(py, exports[name], graphs[name])
                if why:
                    raise SystemExit(f"[preflight] code-intel MCP server does not start for {name}: {why}")
                print(f"[preflight] {name}: MCP server answers initialize", flush=True)
            if any(a in HOOK_ARMS for a in arms) and not args.dry_run:
                ensure_hook_index(py, graphs[name], exports[name])

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    specs = None
    if "P" in arms:
        specs = out / "placebo_specs.json"
        if not specs.exists():
            gdb = next(iter(graphs.values()))
            tmpg = Path(tempfile.mkdtemp(prefix="ab-spec-"))
            shutil.copytree(gdb.parent, tmpg / "g", ignore=shutil.ignore_patterns("build.log", ".complete"))
            subprocess.run([py, str(HERE / "placebo_server.py"), "--dump", "--db", str(tmpg / "g" / gdb.name),
                            "--specs", str(specs), "--python", py], check=True, capture_output=True, cwd=str(tmpg))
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
    jobs = [(t, a, s) for s in range(1, args.seeds + 1) for t in tasks for a in arms
            if (t["id"], a, s) not in done and (not t.get("arms") or a in t["arms"])]
    batch = {
        "model": args.model, "ci_version": ci_ver, "arms": arms, "seeds": args.seeds, "max_turns": args.max_turns,
        "isolation": args.isolation, "tool_search": args.tool_search, "tasks": [t["id"] for t in tasks], "n_jobs_pending": len(jobs),
        "steering_note_sha": hashlib.sha256(STEERING_NOTE.encode()).hexdigest()[:12],
        "prompt_template_sha": hashlib.sha256(PROMPT_TEMPLATE.encode()).hexdigest()[:12],
        "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    if not args.dry_run:
        (out / "batch.json").write_text(json.dumps(batch, indent=2))
    print(f"[run] {len(jobs)} runs ({len(done)} already done): {len(tasks)} tasks × arms {arms} × {args.seeds} seeds, "
          f"model {args.model}, code-intel {ci_ver}", flush=True)

    ctx = {"fixtures": fixtures, "exports": exports, "graphs": graphs, "files": files, "py": py, "ci_ver": ci_ver,
           "specs": specs}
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
            row = {"task_id": t["id"], "class": t["class"], "repo": t["repo"], "arm": a, "seed": s,
                   "model": args.model, "ci_version": ci_ver, "harness_error": repr(e)}
        return job, row

    with cf.ThreadPoolExecutor(max_workers=max(1, args.jobs)) as ex:
        for job, row in ex.map(_do, jobs) if args.jobs <= 1 else (f.result() for f in
                                                                  cf.as_completed([ex.submit(_do, j) for j in jobs])):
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
            print(f"[{n_done}/{len(jobs)}] {t['id']} {a} s{s}: F1 {row.get('f1')} turns {row.get('num_turns')} "
                  f"tok_in {row.get('tokens', {}).get('total_in')} ci_calls {row.get('n_ci_calls')} "
                  f"{row.get('wall_s')}s ${spent[0]:.2f} spent{flag}", flush=True)
    if args.batch_budget_usd and spent[0] >= args.batch_budget_usd:
        print(f"[run] batch budget ${args.batch_budget_usd:.2f} reached (${spent[0]:.2f}); "
              f"{len(jobs) - n_done} runs not started. Re-run the same command to resume.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
