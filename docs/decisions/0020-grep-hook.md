# 0020. Graph answers inside the agent's own Grep results (opt-in hook)

**Status:** Proposed. Shipped opt-in as `code-intel setup --grep-hook`. Its agent-level effect (arm G of the agent
A/B) is not measured yet; arm G's result decides this record.

## Context

Coding agents grep, and they rarely call code-intel's tools. In agent A/B runs (Claude Code headless, Sonnet 5.5,
55 tasks × 2 seeds on click, rich, code-intel and Django):
- **No adoption without help.** With the server connected and nothing else, the agent made a code-intel call in 0%
  of runs, on the base and on current code, with tool search on or off.
- **Rules help only partly.** With `code-intel setup`'s rules, adoption reached 15% with tool search and 35%
  without. Nearly all of it was on impact and who-calls questions.
- **Tool definitions are a cost of their own.** They added between +1,227 and +6,570 tokens to every request
  ([0005](0005-five-tool-mcp-surface.md)).

Meanwhile grep can't answer the questions the graph exists for. In click, `self.fail(` inside `Choice.convert`
calls `ParamType.fail`, while `ctx.fail(` calls `Context.fail`, and grep shows both lines the same way.

## Decision

- **An opt-in hook.** `code-intel setup --grep-hook` writes a Claude Code PostToolUse hook for `Grep` into
  `.claude/settings.local.json` (the personal file). `--no-mcp` sets up the hook without the MCP server, and
  `--remove` takes it out again.
- **What it adds.** After each Grep the hook adds context to the agent's view:
  - per hit line, the symbol the hit is in and the callee the graph resolves for a call on that line;
  - per identifier in the pattern, its definitions and their resolved callers.
  Output is capped at 3,000 characters.
- **How it reads the graph.** It reads `grep_hook.sqlite`, a sidecar index that `setup` builds from the stored graph.
  The index holds defs with their line spans, CALLS edges with their call lines, and each file's size, mtime and
  sha1. The hook itself uses the standard library only (`python -I -S`).
- **Freshness.** A hit gets graph data only when its file still matches the index: same size and mtime, or else
  the same sha1. A hit in an edited file gets only its enclosing symbol, from a fresh parse, and is labelled as
  such. When `code-intel build` rewrites the graph, the next Grep starts a detached index refresh, at most once per
  10 minutes.
  *Since 2026-12-23* the hook does not label what is old: it has graph and index brought up to date and waits, or says nothing.
  Greps that run together share one update: it holds a lock of the system's to its end, however it ends.
- **Safety.** The hook is silent when it has nothing to add, and on any error. It always exits 0.

## Alternatives

- **More rules or steering in the prompt:** measured at 15-35% adoption, and every rule costs tokens on every
  request. It still depends on the agent choosing the tool.
- **Context injected before the tool call (PreToolUse):** it can add general context, but it can't attach an
  answer to a specific hit line, because the hits don't exist yet.
- **Replacing Grep's output (`updatedToolOutput`):**
  - the replacement must match Grep's output shape exactly;
  - it hides what grep itself found;
  - a bug in the hook would corrupt the agent's view.
  Added context can't break the Grep result.
- **Querying Kuzu or importing code_intel from the hook:** hundreds of ms per Grep, and Kuzu can lock against a
  running server.
- **The shared `.claude/settings.json`:** the hook command holds this machine's interpreter and install paths, so it
  belongs in the personal settings file.
- **A persistent hook process:** it would remove about 35 ms of interpreter start per Grep, at the cost of a daemon
  to manage. Not worth it before the agent-level effect is known.

## Evidence

Measured on code-intel `bdc870b`, with graphs of click 8.1.8, rich 13.9.4, code-intel `d5d1d2c` and Django 5.1.4.
- **Replay of 674 real agent Grep calls**, one process per call:
  `python eval/agent_ab/grep_hook_bench.py --runs <batch dir> --cache <harness cache> --ci bdc870b6f44e --out <dir>`.

  | | p50 | p95 |
  |---|---|---|
  | in-process time | 2.6 ms | 9.6 ms |
  | wall time incl. interpreter start, machine at load 29 | 42 ms | 98 ms |

  - 82% of calls annotated, 41% with a resolved callee;
  - about 250 tokens per annotated Grep;
  - 0 errors.
  - The Xcode shim `/usr/bin/python3` cost 162 ms wall, which is why `setup` writes the venv's own interpreter.
- **Index build:** 0.07 s and 0.8 MB for click, and 2.6 s and 35 MB for Django. `code-intel build` is unchanged.
- **A hard case, against an oracle outside code-intel.** For a `\.fail\(` Grep in click, the hook lists exactly the
  10 `ParamType.fail` callers and the 3 `Context.fail` callers that a compiler oracle (pyright) gives.
- **Tests:** `code_intel/tests/test_grep_hook.py`, and the arm G end-to-end test in
  `code_intel/tests/test_agent_ab.py`, which drives `setup`, the hook and the transcript through a fake Claude
  that runs hooks the way Claude Code does.

## Consequences

- **The hook knows only what the graph knows.**
  - Calls inside nested functions are credited to the outer function. Nested defs are 2.5-5.8% of defs in the four
    subjects (an AST count).
  - Calls through untyped receivers have no callee.
  - Both show as "no callee", never as a wrong one. When the graph models nested defs, the hook gets that for free.
- **Claude Code only.** Other agents' hook APIs have not been investigated.
- **The cost is opt-in:** about 42 ms wall and about 250 tokens per annotated Grep.
- **What decides it:** agent A/B arm G, which is arm A's tools plus the hook, with no MCP server. G − A on answer
  quality, tokens and turns decides whether the hook becomes a `setup` default.
