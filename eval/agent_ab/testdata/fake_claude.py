#!/usr/bin/env python3
"""A stand-in for ``claude -p --output-format stream-json`` used by the harness tests: it replays a canned
transcript. With an MCP server in --mcp-config it makes one code-intel call; it answers with FAKE_ANSWER (JSON).
Like Claude Code, it runs the PostToolUse hooks for Grep in .claude/settings.local.json (the Grep result is
FAKE_GREP_CONTENT) and, with --include-hook-events, reports each as a hook_response event. FAKE_EDIT="path=text"
writes a file in the work dir, as an agent fixing an issue (R7) does. FAKE_ENV_LOG gets the context-isolation
variables the harness set."""

import json
import os
import subprocess
import sys

argv = sys.argv[1:]
if argv == ["--version"]:
    print("0.0.0 (fake Claude Code)")
    sys.exit(0)
cfg = json.loads(open(argv[argv.index("--mcp-config") + 1]).read())
has_mcp = bool(cfg.get("mcpServers"))
model = argv[argv.index("--model") + 1]
answer = json.loads(os.environ.get("FAKE_ANSWER", '["src/shop/cart.py:Cart.total"]'))
tools = ["Bash", "Glob", "Grep", "Read"] + (["mcp__codeintel__query", "mcp__codeintel__impact"] if has_mcp else [])
ev = [
    {
        "type": "system",
        "subtype": "init",
        "tools": tools,
        "model": model,
        "mcp_servers": [{"name": "codeintel", "status": os.environ.get("FAKE_MCP_STATUS", "connected")}] if has_mcp else [],
    },
    {
        "type": "assistant",
        "message": {
            "id": "m1",
            "usage": {"input_tokens": 10, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 0, "output_tokens": 50},
            "content": [{"type": "tool_use", "id": "t1", "name": "Grep", "input": {}}]
            + ([{"type": "tool_use", "id": "t2", "name": "mcp__codeintel__impact", "input": {}}] if has_mcp else []),
        },
    },
    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x"}]}},
    {
        "type": "assistant",
        "message": {
            "id": "m2",
            "usage": {"input_tokens": 5, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 1000, "output_tokens": 30},
            "content": [{"type": "text", "text": "done"}],
        },
    },
    {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 2,
        "duration_ms": 1234,
        "total_cost_usd": 0.01,
        "result": "Found it.\n```json\n" + json.dumps({"answer": answer}) + "\n```",
        "usage": {"input_tokens": 15, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 1000, "output_tokens": 80},
    },
]
grep_input = {"pattern": os.environ.get("FAKE_GREP_PATTERN", "subtotal"), "output_mode": "content"}
grep_result = {"mode": "content", "content": os.environ.get("FAKE_GREP_CONTENT", ""), "numLines": 1}
ev[1]["message"]["content"][0]["input"] = grep_input
hook_evs = []
settings = os.path.join(os.getcwd(), ".claude", "settings.local.json")
if os.path.exists(settings) and "project" in ",".join(argv) + "local":
    with open(settings) as fh:
        groups = json.load(fh).get("hooks", {}).get("PostToolUse", [])
    for g in groups:
        if g.get("matcher") not in ("Grep", "*", "", None):
            continue
        for h in g.get("hooks", []):
            payload = {
                "tool_name": "Grep",
                "tool_input": grep_input,
                "tool_response": grep_result,
                "cwd": os.getcwd(),
                "hook_event_name": "PostToolUse",
            }
            p = subprocess.run(
                h["command"],
                shell=True,
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env={**os.environ, "CLAUDE_PROJECT_DIR": os.getcwd()},
                check=False,
            )
            hook_evs.append(
                {
                    "type": "system",
                    "subtype": "hook_response",
                    "hook_event": "PostToolUse",
                    "hook_name": "PostToolUse:Grep",
                    "stdout": p.stdout,
                    "stderr": p.stderr,
                    "exit_code": p.returncode,
                    "outcome": "success" if p.returncode == 0 else "error",
                }
            )
if "--include-hook-events" in argv:
    ev[3:3] = hook_evs
if os.environ.get("FAKE_EDIT"):  # R7: "path=text" — the agent's fix, written into the work dir
    path, _, text = os.environ["FAKE_EDIT"].partition("=")
    with open(path, "w") as fh:
        fh.write(text)
if os.environ.get("FAKE_ENV_LOG"):  # lets a test see the isolation the harness gave the agent
    keys = (
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
        "CLAUDE_CODE_DISABLE_CLAUDE_MDS",
        "CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS",
        "GIT_CEILING_DIRECTORIES",
    )
    with open(os.environ["FAKE_ENV_LOG"], "a") as fh:
        fh.write(json.dumps({k: os.environ.get(k) for k in keys}) + "\n")
if os.environ.get("FAKE_CWD_LOG"):  # lets a test see which work dir the harness ran the agent in
    with open(os.environ["FAKE_CWD_LOG"], "a") as fh:
        fh.write(os.getcwd() + "\n")
for e in ev:
    print(json.dumps(e))
