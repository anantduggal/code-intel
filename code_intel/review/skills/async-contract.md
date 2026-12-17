---
name: async-contract
description: A function became or stopped being async, or awaits something new; check its callers and blocking work on the loop.
triggers:
  - {flip: [async]}
  - {tags_any: [awaits], lines: added}
  - {fact: async-contract}
views: [callers, contract]
replaces: async  # the per-class checklist (#8) this skill supersedes in a routed review
version: 1
source: "our wording; idea of loading a checklist per failure mode from TerraShark (MIT)"
---
- Became `async`: every caller in [callers] must await or schedule it. A sync caller gets a coroutine object and the work never runs.
- Stopped being `async`: a caller in [callers] that still awaits it fails at runtime.
- Blocking work inside `async def` (a sync HTTP or DB client, `time.sleep`, file or subprocess I/O) stalls every task on the loop.
- A task created and neither awaited nor kept: its errors vanish and it can be collected mid-run.
- State read before an `await` and written after it: another task can change it in between.
- A new await on network I/O with no timeout can hang; a bare or `BaseException` handler around an await swallows cancellation.
