#!/usr/bin/env python3
"""Gate for a sanity batch (``sanity/*.yaml``, whose prompts force one named code-intel call).

Exit 0 only if every run of an MCP arm (B, C, P, S) connected its server, made at least one code-intel call, and got
no error back from any code-intel call. P's replies are empty by design, so P only needs the call.

    python eval/agent_ab/sanity_check.py <batch dir>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> int:
    rows = [json.loads(x) for x in (Path(sys.argv[1]) / "results.jsonl").read_text().splitlines() if x.strip()]
    bad = []
    for r in rows:
        if r["arm"] not in ("B", "C", "P", "S"):
            continue
        why = r.get("harness_error") or ("" if r.get("used_ci") else "no code-intel call")
        if not why and r.get("ci_errors"):
            why = f"{r['ci_errors']} code-intel call(s) returned an error"
        tools = ",".join(r.get("ci_sequence") or []) or "-"
        print(f"{'FAIL' if why else 'ok  '} {r['task_id']} {r['arm']} s{r['seed']}: ci calls {tools}"
              + (f" ({why})" if why else ""))
        if why:
            bad.append(r)
    n = sum(1 for r in rows if r["arm"] in ("B", "C", "P", "S"))
    print(f"sanity: {n - len(bad)}/{n} MCP-arm runs reached code-intel")
    return 1 if bad or not n else 0


if __name__ == "__main__":
    raise SystemExit(main())
