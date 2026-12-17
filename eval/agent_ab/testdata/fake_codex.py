#!/usr/bin/env python3
"""A stand-in for ``codex exec --json`` used by the harness tests: it replays a canned JSONL run in the shape of
codex-cli 0.178. With an ``mcp_servers.codeintel`` override it makes one code-intel call (FAKE_MCP_FAIL=1: the call
fails). It answers with FAKE_ANSWER (JSON) in its last agent message, and writes that message to ``-o FILE``.
FAKE_ARGV_LOG gets its argv, one JSON line per run."""

import json
import os
import sys

argv = sys.argv[1:]
if argv == ["--version"]:
    print("codex-cli 0.0.0-fake")
    sys.exit(0)
if os.environ.get("FAKE_ARGV_LOG"):
    with open(os.environ["FAKE_ARGV_LOG"], "a") as fh:
        fh.write(json.dumps({"argv": argv, "cwd": os.getcwd()}) + "\n")
has_mcp = any(a.startswith("mcp_servers.codeintel.command=") for a in argv)
answer = json.loads(os.environ.get("FAKE_ANSWER", '["src/shop/cart.py:Cart.total"]'))
final = "Found it.\n```json\n" + json.dumps({"answer": answer}) + "\n```"
items = [
    {"id": "item_0", "type": "reasoning", "text": "look for Cart"},
    {"id": "item_1", "type": "command_execution", "command": "bash -lc 'rg total'", "exit_code": 0, "status": "completed"},
]
if has_mcp:
    failed = os.environ.get("FAKE_MCP_FAIL") == "1"
    items.append(
        {"id": "item_2", "type": "mcp_tool_call", "server": "codeintel", "tool": "context", "status": "failed" if failed else "completed"}
    )
items.append({"id": "item_9", "type": "agent_message", "text": final})
events: list[dict] = [{"type": "thread.started", "thread_id": "t-1"}, {"type": "turn.started"}]
events += [{"type": "item.completed", "item": it} for it in items]
events.append(
    {
        "type": "turn.completed",
        "usage": {"input_tokens": 3000, "cached_input_tokens": 1000, "output_tokens": 200, "reasoning_output_tokens": 120},
    }
)
for e in events:
    print(json.dumps(e))
out = argv[argv.index("-o") + 1]
with open(out, "w") as fh:
    fh.write(final)
