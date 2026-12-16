"""Replay PreToolUse events through the real augmentation hook and count injections.

Usage::

    uv run --python 3.12 python eval/retrieval/hook_replay.py --repo R [--out result.json]

- generic: 20 routine shell commands (Bash) + 10 routine search patterns (Grep). Injecting graph context here is noise.
- specific: 100 Grep patterns that are real symbol names of the repo (seed 1). Injecting here is the point.
Each event goes through ``code_intel.agent.augmentation.augment_tool_call`` exactly as the hook runs it.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from queries import SYMBOL_KINDS, is_test_node, load_graph  # noqa: E402

GENERIC_BASH = [
    "git status",
    "git diff HEAD~1",
    "python -m pytest -q",
    "uv run pytest tests/ -x",
    "pip install -e .",
    "make test",
    "npm run build",
    "ruff check .",
    "python setup.py develop",
    "docker compose up -d",
    "grep -rn TODO .",
    "find . -name '*.py' | wc -l",
    "git log --oneline -20",
    "python -c 'import sys; print(sys.version)'",
    "pytest -k test_search -v",
    "black --check .",
    "mypy .",
    "git checkout -b fix/query",
    "tail -f build.log",
    "env | sort",
]
GENERIC_GREP = ["TODO", "import os", "def test_", "return None", "print(", "logger", "raise", "except Exception", "self", "config"]


def main() -> None:
    from code_intel.agent.augmentation import augment_tool_call

    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True, type=Path)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()
    repo = args.repo.resolve()

    graph = load_graph(repo / ".code-intel")
    names = sorted({n.name for n in graph.iter_nodes() if n.kind.value in SYMBOL_KINDS and not is_test_node(n) and len(n.name) >= 4})
    specific = random.Random(1).sample(names, min(100, len(names)))

    latencies: list[float] = []

    def injects(tool: str, tool_input: dict) -> bool:
        t0 = time.perf_counter()
        out = augment_tool_call({"tool_name": tool, "tool_input": tool_input, "cwd": str(repo)}, str(repo))
        latencies.append((time.perf_counter() - t0) * 1000)
        return bool(out) and "Run `code-intel build`" not in out

    leaks_bash = [c for c in GENERIC_BASH if injects("Bash", {"command": c})]
    leaks_grep = [p for p in GENERIC_GREP if injects("Grep", {"pattern": p})]
    kept = sum(1 for s in specific if injects("Grep", {"pattern": s}))
    latencies.sort()
    result = {
        "repo": repo.name,
        "generic_bash_injected": len(leaks_bash),
        "generic_bash_n": len(GENERIC_BASH),
        "generic_grep_injected": len(leaks_grep),
        "generic_grep_n": len(GENERIC_GREP),
        "specific_kept": kept,
        "specific_n": len(specific),
        "leaks": leaks_bash + leaks_grep,
        "latency_ms": {"p50": round(statistics.median(latencies), 1), "p95": round(latencies[int(0.95 * len(latencies)) - 1], 1)},
    }
    print(
        f"## hook replay {repo.name}: generic Bash injected {len(leaks_bash)}/{len(GENERIC_BASH)}, "
        f"generic Grep injected {len(leaks_grep)}/{len(GENERIC_GREP)}, specific kept {kept}/{len(specific)}; "
        f"latency p50 {result['latency_ms']['p50']} ms, p95 {result['latency_ms']['p95']} ms\n  leaks: {result['leaks']}"
    )
    if args.out:
        args.out.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
