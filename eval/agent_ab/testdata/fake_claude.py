#!/usr/bin/env python3
"""A stand-in for ``claude -p --output-format stream-json`` used by the harness tests: it replays a canned
transcript. With an MCP server in --mcp-config it makes one code-intel call; it answers with FAKE_ANSWER (JSON)."""
import json
import os
import sys

argv = sys.argv[1:]
cfg = json.loads(open(argv[argv.index("--mcp-config") + 1]).read())
has_mcp = bool(cfg.get("mcpServers"))
model = argv[argv.index("--model") + 1]
answer = json.loads(os.environ.get("FAKE_ANSWER", '["src/shop/cart.py:Cart.total"]'))
tools = ["Bash", "Glob", "Grep", "Read"] + (["mcp__codeintel__query", "mcp__codeintel__impact"] if has_mcp else [])
ev = [
    {"type": "system", "subtype": "init", "tools": tools, "model": model,
     "mcp_servers": [{"name": "codeintel", "status": os.environ.get("FAKE_MCP_STATUS", "connected")}]
     if has_mcp else []},
    {"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 10, "cache_creation_input_tokens": 1000,
                                                            "cache_read_input_tokens": 0, "output_tokens": 50},
                                      "content": [{"type": "tool_use", "id": "t1", "name": "Grep", "input": {}}]
                                      + ([{"type": "tool_use", "id": "t2", "name": "mcp__codeintel__impact",
                                           "input": {}}] if has_mcp else [])}},
    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x"}]}},
    {"type": "assistant", "message": {"id": "m2", "usage": {"input_tokens": 5, "cache_creation_input_tokens": 0,
                                                            "cache_read_input_tokens": 1000, "output_tokens": 30},
                                      "content": [{"type": "text", "text": "done"}]}},
    {"type": "result", "subtype": "success", "is_error": False, "num_turns": 2, "duration_ms": 1234,
     "total_cost_usd": 0.01, "result": "Found it.\n```json\n" + json.dumps({"answer": answer}) + "\n```",
     "usage": {"input_tokens": 15, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 1000,
               "output_tokens": 80}},
]
for e in ev:
    print(json.dumps(e))
