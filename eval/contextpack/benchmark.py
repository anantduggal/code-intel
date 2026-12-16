"""Score the visible pack and depth-two impact JSON on the same agent_ab impact tasks.

Run as python -m eval.contextpack.benchmark --graphs DIR --tasks 'glob/*.yaml'.
DIR/<fixture>/graph.db must match the fixture SHA. Each question supplies the
symbol and file. Only the scorer sees the gold items. One JSON record per task.
"""

import argparse
import contextlib
import io
import json
import re
from collections.abc import Iterable
from pathlib import Path

from code_intel.advanced.resolve import resolve
from code_intel.cli_graph.commands import open_graph
from code_intel.cli_graph.queries import impact_data
from code_intel.cli_graph.render import Out, label, render_impact
from code_intel.contextpack.callers import caller_pack
from code_intel.db import KuzuAdapter
from eval.agent_ab.run import load_tasks, task_k
from eval.agent_ab.score import score_items

QUESTION = re.compile(r"`([^`]+)` \(defined in `([^`]+)`\)")
ROW = re.compile(r"^#[1-9]\d* (.+?) def=", re.MULTILINE)


def question_target(question: str) -> str:
    """Extract the path and symbol literally named in the question."""
    match = QUESTION.search(question)
    if not match:
        raise ValueError("Expected a named impact target and definition path")
    return f"{match[2]}:{match[1]}"


def _result(items: list[str], gold: list[str], k: int, text: str) -> dict:
    return {"items": items, "chars": len(text), **score_items(items, gold, k=k)["at_k"]}


def compare(adapter: KuzuAdapter, question: str, gold: list[str], k: int) -> dict:
    """Grade only whole visible callers, preserving each arm's order and counting missing nodes."""
    target = question_target(question)
    match = resolve(adapter, target)
    if not match.best or match.ambiguous or match.how.startswith("nearest"):
        empty = _result([], gold, k, "")
        return {"error": "unresolved", "impact": empty, "pack": empty, "compact_chars": 0}
    data = impact_data(adapter, match.best.id, depth=2)
    items = [
        f"{row['file_path']}:{label(row)}"
        for tier in data["tiers"].values()
        for row in tier
        if row["kind"] in ("Function", "Method") and not row["is_test"]
    ]
    text = caller_pack(adapter, target, depth=2, budget=600) + "\n"
    with contextlib.redirect_stdout(io.StringIO()) as terminal:
        render_impact(Out(color=False), data, limit=20)
    return {
        "terminal_chars": len(terminal.getvalue()),
        "names_only_chars": len("\n".join(items)) + 1,
        "impact": _result(items, gold, k, json.dumps(data, indent=2, default=str) + "\n"),
        "compact_chars": len(json.dumps(data, separators=(",", ":"))) + 1,
        "pack": _result(ROW.findall(text), gold, k, text),
        "text": text,
    }


def records(graphs: Path, patterns: list[str]) -> Iterable[dict]:
    """Emit per-task predictions and gold for loss diagnosis."""
    for task in load_tasks(patterns):
        if task["class"] != "impact" or "two levels" not in task["question"]:
            raise ValueError(f"Expected a two-hop impact task: {task['id']}")
        gold = task["truth"]["items"]
        with open_graph(str(graphs / task["repo"] / "graph.db")) as db:
            result = compare(db, task["question"], gold, task_k(task) or 10)
        yield {"id": task["id"], "gold": gold, **result}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--graphs", type=Path, required=True)
    parser.add_argument("--tasks", nargs="+", required=True)
    args = parser.parse_args()
    for record in records(args.graphs, args.tasks):
        print(json.dumps(record), flush=True)
