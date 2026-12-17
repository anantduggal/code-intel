#!/usr/bin/env python3
"""A stand-in retrieval pipeline for the harness tests, speaking pipeline_agent.py's contract. It refuses to answer
when the graph is not where code-intel's CLI finds it under <repo>/.code-intel (graph.db, or since graph revisions
the graphs/<rev>/graph.db that CURRENT names), answers FAKE_ANSWER (JSON),
and reports one LLM call for arm RL, none for R (FAKE_LLM_CALLS overrides)."""

import argparse
import json
import os
import sys
import time
from pathlib import Path

if sys.argv[1:] == ["--version"]:
    print("fake-pipeline 0.0.0")
    sys.exit(0)
ap = argparse.ArgumentParser()
for flag in ("--repo", "--prompt-file", "--out", "--arm", "--model"):
    ap.add_argument(flag, required=True)
a = ap.parse_args()


def graph_there(state: Path) -> bool:
    try:
        rev = json.loads((state / "CURRENT").read_text())["rev"]
    except (OSError, ValueError, KeyError, TypeError):
        return (state / "graph.db").exists()
    return (state / "graphs" / str(rev) / "graph.db").exists()


if not graph_there(Path(a.repo) / ".code-intel") or "Where" not in Path(a.prompt_file).read_text():
    sys.exit(3)
time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))
calls = int(os.environ.get("FAKE_LLM_CALLS", "1" if a.arm == "RL" else "0"))
usage = {"model": a.model, "input_tokens": 4000 * calls, "cached_input_tokens": 0, "output_tokens": 100 * calls}
answer = json.loads(os.environ.get("FAKE_ANSWER", '["src/shop/cart.py:Cart.total"]'))
Path(a.out).write_text(json.dumps({"answer": answer, "llm_calls": calls, "usage": usage}))
