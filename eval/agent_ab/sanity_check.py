#!/usr/bin/env python3
"""Gate for a sanity batch (``sanity/*.yaml``: each prompt forces one named tool call).

Exit 0 only if:
- every run of an MCP arm (B, C, P, S, DS) connected its server, made at least one code-intel call, and had no call
  fail. P's replies are empty by design, so P only needs the call. A call the server ANSWERED with an error of its own
  (Codex reports it apart: e.g. "No symbol named X" for a name the agent guessed) is listed, not failed.
- every arm-G run of a Grep task (``sanity_tool: Grep``) had its code-intel Grep hook fire, with no hook error.
- every arm-A run of a Grep task shows no hook event at all (the control: the hook comes only from setup).

    python eval/agent_ab/sanity_check.py <batch dir>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from run import MCP_ARMS  # one list of the arms that have a server


def verdict(r: dict) -> str | None:
    """'' when the run passes, a reason when it fails, None when the gate does not judge it."""
    if r.get("harness_error"):
        return r["harness_error"]
    grep_task = r.get("sanity_tool") == "Grep"
    if r["arm"] in MCP_ARMS and not grep_task:
        return _judge_mcp(r)
    if grep_task and r["arm"] in GREP_JUDGES:
        return GREP_JUDGES[r["arm"]](r, (r.get("hook_events") or {}).get("PostToolUse", 0))
    return None


def _judge_mcp(r: dict) -> str:
    """An MCP arm: at least one code-intel call, none of them failed."""
    if not r.get("used_ci"):
        return "no code-intel call"
    return f"{r['ci_errors']} code-intel call(s) failed" if r.get("ci_errors") else ""


def _judge_g(r: dict, hooks: int) -> str:
    """Arm G on a Grep task: it grepped, the hook fired, and no hook errored."""
    if not (r.get("tool_calls") or {}).get("Grep"):
        return "no Grep call"
    if not hooks and not r.get("hook_calls"):
        return "Grep hook did not fire"
    if r.get("hook_errors") or r.get("hook_failures"):
        return f"hook errors {r.get('hook_errors', 0)}, failures {r.get('hook_failures', 0)}"
    return ""


def _judge_a(r: dict, hooks: int) -> str:
    """Arm A on a Grep task, the control: no hook event at all."""
    return f"control arm A shows {hooks} hook event(s)" if hooks or r.get("hook_calls") else ""


GREP_JUDGES = {"G": _judge_g, "A": _judge_a}


def _details(r: dict) -> str:
    """The calls a run made, how often G's hook fired, and the calls the server answered with an error."""
    out = f"ci calls {','.join(r.get('ci_sequence') or []) or '-'}"
    if r.get("sanity_tool") == "Grep":
        out += f", hook fired {(r.get('hook_events') or {}).get('PostToolUse', 0)}x"
    if r.get("ci_error_answers"):
        out += f", {r['ci_error_answers']} answered with an error"
    return out


def main() -> int:
    rows = [json.loads(x) for x in (Path(sys.argv[1]) / "results.jsonl").read_text().splitlines() if x.strip()]
    bad, n = [], 0
    for r in rows:
        why = verdict(r)
        if why is None:
            continue
        n += 1
        print(f"{'FAIL' if why else 'ok  '} {r['task_id']} {r['arm']} s{r['seed']}: {_details(r)}"
              + (f" ({why})" if why else ""))
        if why:
            bad.append(r)
    print(f"sanity: {n - len(bad)}/{n} judged runs passed (MCP arms reached code-intel; G's Grep hook fired; "
          f"A clean)")
    return 1 if bad or not n else 0

if __name__ == "__main__":
    raise SystemExit(main())
