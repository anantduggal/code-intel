#!/usr/bin/env python3
"""Gate for a sanity batch (``sanity/*.yaml``: each prompt forces one named tool call).

Exit 0 only if:
- every run of an MCP arm (B, C, P, S) connected its server, made at least one code-intel call, and got no error back
  from any code-intel call. P's replies are empty by design, so P only needs the call.
- every arm-G run of a Grep task (``sanity_tool: Grep``) had its code-intel Grep hook fire, with no hook error.
- every arm-A run of a Grep task shows no hook event at all (the control: the hook comes only from setup).

    python eval/agent_ab/sanity_check.py <batch dir>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

MCP_ARMS = ("B", "C", "P", "S")


def verdict(r: dict) -> str | None:
    """'' when the run passes, a reason when it fails, None when the gate does not judge it."""
    grep_task = r.get("sanity_tool") == "Grep"
    hooks = (r.get("hook_events") or {}).get("PostToolUse", 0)
    if r.get("harness_error"):
        return r["harness_error"]
    if r["arm"] in MCP_ARMS and not grep_task:
        if not r.get("used_ci"):
            return "no code-intel call"
        return f"{r['ci_errors']} code-intel call(s) returned an error" if r.get("ci_errors") else ""
    if r["arm"] == "G" and grep_task:
        if not (r.get("tool_calls") or {}).get("Grep"):
            return "no Grep call"
        if not hooks and not r.get("hook_calls"):
            return "Grep hook did not fire"
        if r.get("hook_errors") or r.get("hook_failures"):
            return f"hook errors {r.get('hook_errors', 0)}, failures {r.get('hook_failures', 0)}"
        return ""
    if r["arm"] == "A" and grep_task:
        return f"control arm A shows {hooks} hook event(s)" if hooks or r.get("hook_calls") else ""
    return None


def main() -> int:
    rows = [json.loads(x) for x in (Path(sys.argv[1]) / "results.jsonl").read_text().splitlines() if x.strip()]
    bad, n = [], 0
    for r in rows:
        why = verdict(r)
        if why is None:
            continue
        n += 1
        tools = ",".join(r.get("ci_sequence") or []) or "-"
        hook = f", hook fired {(r.get('hook_events') or {}).get('PostToolUse', 0)}x" if r.get("sanity_tool") == "Grep" else ""
        print(f"{'FAIL' if why else 'ok  '} {r['task_id']} {r['arm']} s{r['seed']}: ci calls {tools}{hook}"
              + (f" ({why})" if why else ""))
        if why:
            bad.append(r)
    print(f"sanity: {n - len(bad)}/{n} judged runs passed (MCP arms reached code-intel; G's Grep hook fired; "
          f"A clean)")
    return 1 if bad or not n else 0

if __name__ == "__main__":
    raise SystemExit(main())
