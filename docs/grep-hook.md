# Grep hook: code-graph answers inside the agent's own Grep results

```bash
code-intel build
code-intel setup --agents claude --grep-hook
```

This sets up the MCP server, the rules and the hook. `code-intel setup --agents claude --grep-hook --no-mcp` sets up the hook alone. `code-intel setup --agents claude --remove`
takes all of it out again.

Coding agents grep. In our agent A/B runs they rarely called a code-intel MCP tool unprompted, even with
registration and rules. The Grep hook doesn't wait for them to adopt one: it adds the graph's answers to the result
of the tool they already use.
Why it is built this way, and what lost: [decision 0020](decisions/0020-grep-hook.md).

`--grep-hook` (opt-in, Claude Code only) writes PostToolUse hooks for `Grep` and Bash searches into `.claude/settings.local.json`.
That is the personal settings file, because the command holds this machine's interpreter and install paths. Every
other setting and hook in the file is kept.

If you set this up when the hook handled only Grep, run `code-intel setup --agents claude --grep-hook --no-mcp` again.
In Bash, the hook looks for `rg`, `grep`, `egrep`, `fgrep` or `git grep` at the start of a command, even after another step such as
`cd app && grep -rn checkout src | head`. It skips filters such as `cat log.txt | grep FAIL`.
One Bash call gets one answer when the graph knows a name in the search pattern. Use `-n` for details on each hit.
Claude Code has to allow the command and match a search step before the hook runs. It can ask for permission for
`git -C app grep checkout` and skip searches inside loops or command substitutions.

After each Grep, the agent's context also gets:
- **per hit line:** the symbol the hit is in, and the callee the graph resolves for a call on that line. So
  `self.fail(` in `Choice.convert` shows as `-> calls ParamType.fail`, not `Context.fail`. A callee that the call may reach, but
  not surely, has `(uncertain)` behind it.
- **per identifier in the pattern:** its definitions, and the callers the graph resolved for each, including calls
  through `self`, `super()` and subclasses.

## Cost

These numbers were measured on code-intel bdc870b, with graphs of click 8.1.8 (934813e), rich 13.9.4 (43d3b04),
code-intel itself (d5d1d2c) and Django 5.1.4 (2d4add1). They come from one replay:

```bash
python eval/agent_ab/grep_hook_bench.py --runs <agent-ab batch dir> --cache <agent-ab cache> --ci bdc870b6f44e --out <dir>
```

That command replays every Grep call in the batch's transcripts through the hook, one process per call, and writes
`grep_hook_summary.json`.

- **Build time:** no change. `code-intel build` is untouched. The hook reads a small SQLite index
  (`grep_hook.sqlite`, next to the graph), which `setup` builds once: 0.07 s and 0.8 MB for click, 2.6 s and 35 MB
  for Django.
- **Latency per Grep**, from 674 real agent Grep calls (an earlier 43-task agent A/B batch):
  - in-process work: 2.6 ms at p50, 9.6 ms at p95;
  - wall time including interpreter start: 42 ms at p50 on a machine at load 29, of which about 35 ms is the start.

  The hook imports only the standard library (`python -I -S`), never code_intel or the graph's database.
- **Tokens:** about 250 per annotated Grep. 82% of the replayed calls got an annotation, and output is capped at
  3,000 characters.

## Correctness and freshness

- The hook answers for the code as it is now. At each Grep it asks whether every indexed file still is what the graph's build read
  (size and mtime, or else the digest) and whether git holds the same files.
- Where not, it has the graph [brought up to date](freshness.md#a-question-brings-the-graph-up-to-date), then its index, and waits for
  both. So the first Grep after an edit takes as long as an update.
- It waits for edits in Go, Python, TypeScript and JavaScript. For an edited file of another language it says nothing of the lines in it
  until the next build.
- An update that takes longer than 8 seconds goes on without the hook: that Grep gets nothing, and the next one has it. Greps that
  run together share one update.
- The hook is silent when it has nothing to add, and on any error. It always exits 0, so it can't break a Grep.
- It knows only what the graph knows. Two known gaps:
  - A call inside a nested function is credited to the outer function. Nested defs are 2.5–5.8% of the defs in
    click, rich, code-intel and Django.
  - A call through a receiver the graph cannot type (`_adapter.init_db()` on a module-level variable) has no callee
    and no caller entry.

  The identifier block says "dynamic calls may be missing" for this reason.

## Measuring it

Arm G of the agent A/B harness (`eval/agent_ab`) is arm A's tools plus this hook, with no MCP server. G − A is the
hook's effect on answer quality, tokens and turns. The report's "Grep hook" section shows whether the hook fired,
its latency, and how much context it added. `CODE_INTEL_HOOK_LOG=<file>` makes the hook log one JSON line per call;
it is off by default.
