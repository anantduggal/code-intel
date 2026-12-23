"""A retrieval pipeline as an "agent" of the A/B harness: BEAT_SOTA A8 arm (3) and A10 arm (5) run on the same tasks,
with the same prompt and the same scorer as Claude Code and Codex, so R6 compares them paired.

Why a contract instead of an importer: R6's bar is about wall time and $, and those must be measured the same way for
every arm. The harness starts the pipeline, times it, reads its answer and usage, and prices the tokens itself.

Arms:
- ``R``: code-intel retrieval only, no LLM (A8 arm 3, the $0 headline). Exactly 0 LLM calls.
- ``RL``: retrieval, then EXACTLY ONE LLM call that reads the top-K candidates and re-ranks them (A10 arm 5). K and
  the model are fixed in the lane STATUS before any run; ``--model`` is passed through.

The contract. The harness runs, with the work dir as cwd (the subject at the task's commit; its graph at
``.code-intel/graph.db``, where a user's ``code-intel build`` puts it; the code-intel under test first on PATH)::

    <pipeline-bin> --repo <work dir> --prompt-file <file> --out <answer.json> --arm R|RL --model <model>

(and ``<pipeline-bin> --version`` prints one line naming the pipeline and its version, recorded per batch).

The prompt file holds the task prompt every agent gets. The pipeline writes ``answer.json``::

    {"answer": ["path:Qualified.name", ...],             # ranked, most likely first
     "llm_calls": 0,                                      # LLM requests made (R: 0, RL: 1)
     "usage": {"model": "...", "input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}}

and exits 0. Optional keys, kept in the row as evidence: ``points`` (per answer item, the lines it says must change:
``{"symbol", "start_line", "end_line"}``, for A8's exact point), ``candidate_ids`` (what the re-rank saw) and
``failure`` (the pipeline's own note, e.g. the LLM call timed out: the run stands, with the answer it wrote), and
``models`` (every model the run used besides ``usage.model``, e.g. an embedder: their training cutoffs are recorded,
BEAT_SOTA A6 / A20(c)).

Cost is the harness's: tokens × code_intel/review/prices.toml for ``usage.model``; $0 for a run that made no LLM call;
n/a when the model is unpriced, or when an LLM call was made but reported no usage (it may still have been billed).
A run the harness stops at ``--timeout`` is a miss, as an agent's is, never a harness error.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from code_intel.review.price import Price

PIPELINE_ARMS = ("R", "RL")
LLM_CALLS = {"R": 0, "RL": 1}  # the arm's definition: anything else is not that arm


def pipeline_argv(pipeline_bin: str, arm: str, model: str, work: Path, prompt_file: Path, out: Path) -> list[str]:
    return [pipeline_bin, "--repo", str(work), "--prompt-file", str(prompt_file), "--out", str(out), "--arm", arm, "--model", model]


def read_answer(path: Path) -> tuple[dict, str]:
    """(the pipeline's answer.json, '' or why it is unusable)."""
    try:
        doc = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        return {}, f"no readable answer.json ({type(e).__name__})"
    if not isinstance(doc, dict) or not isinstance(doc.get("answer"), list):
        return {}, "answer.json has no `answer` list"
    return doc, ""


def parse_pipeline(doc: dict, problem: str, price: Price | None, timed_out: bool = False) -> dict[str, Any]:
    """The row fields of a pipeline run, under the names parse_stream gives an agent run. The answer is wrapped in the
    JSON block every agent writes, so one scorer reads all arms."""
    usage = doc.get("usage") or {}
    counts = Counter({k: int(usage.get(k) or 0) for k in ("input_tokens", "cached_input_tokens", "output_tokens")})
    return {
        "final_text": "```json\n" + json.dumps({"answer": doc.get("answer") or []}) + "\n```",
        "result_subtype": "error" if problem else "success",
        "is_error": bool(problem),
        "pipeline_error": problem,
        "num_turns": int(doc.get("llm_calls") or 0),
        "llm_calls": doc.get("llm_calls"),
        "cost_usd": _cost(counts, doc.get("llm_calls"), price),
        "tokens": _tokens(counts),
        "model_reported": usage.get("model"),
        "models_used": [str(m) for m in doc.get("models") or []],
        "pipeline_timed_out": timed_out,
        "points": doc.get("points") or [],
        "candidate_ids": doc.get("candidate_ids") or [],
        "pipeline_failure": doc.get("failure"),
        "tool_calls": {},
        "n_tool_calls": 0,
        "n_ci_calls": 1,
        "ci_sequence": ["retrieval"],
        "used_ci": True,
        "has_init": True,
        "has_result_event": not problem,
    }


def _cost(counts: Counter, llm_calls: Any, price: Price | None) -> float | None:
    """Tokens at list price; $0 with no LLM call; n/a for a call that reported no usage (it may have been billed)."""
    from codex_agent import cost_usd  # one pricing rule for every agent that reports tokens

    if counts["input_tokens"] + counts["output_tokens"]:
        return cost_usd(counts, price)
    return 0.0 if llm_calls == 0 else None


def _tokens(counts: Counter) -> dict[str, int]:
    total_in, cached, out = counts["input_tokens"], counts["cached_input_tokens"], counts["output_tokens"]
    return {
        "input": total_in - cached,
        "cache_creation": 0,
        "cache_read": cached,
        "output": out,
        "total_in": total_in,
        "total": total_in + out,
    }


def pipeline_problem(arm: str, parsed: dict) -> str:
    """A pipeline run that failed, or made another number of LLM calls than its arm allows, is not that arm. One the
    harness stopped at --timeout is a miss of that arm."""
    if arm not in PIPELINE_ARMS or parsed.get("pipeline_timed_out"):
        return ""
    if parsed.get("pipeline_error"):
        return f"pipeline: {parsed['pipeline_error']}"
    if parsed.get("llm_calls") != LLM_CALLS[arm]:
        return f"arm {arm} must make exactly {LLM_CALLS[arm]} LLM call(s), made {parsed.get('llm_calls')!r}"
    return ""
