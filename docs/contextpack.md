# Give an agent a caller map

When a task names a function to change, start by checking which calls depend on it.
From a checkout of Click 8.1.8 with code-intel installed, run

```sh
code-intel build
code-intel pack src/click/_compat.py:term_len --depth 2 --budget 600
```

The first few lines show where the target is defined and where callers use it.

```text
#0 src/click/_compat.py:term_len def=567
Graph candidates (depth 2). Non-test functions and methods only. Verify in source and grep for missing callers.
#1 src/click/_termui_impl.py:ProgressBar.render_progress def=230 calls #0 at 247 conf=1.00
#2 src/click/formatting.py:measure_table def=12 calls #0 at 17 conf=1.00
#3 src/click/formatting.py:wrap_text def=29 calls #0 at 85 conf=1.00
```

Later, `HelpFormatter.write_text` points to `#3`. Follow that number back to
`wrap_text`, which calls `term_len`. Open the line after `at` to check the call.
A question mark means that line was unavailable. The confidence belongs to
that one graph edge. It says nothing about how many other callers are missing.

## How to use the result

Paste the output alongside the task as repository data. Check the cited lines,
then search for the target and direct callers before deciding an edit is complete.
Dynamic dispatch, callbacks, callers outside the index and a stale build can
all leave gaps. A map with no callers cannot establish that deletion is safe.

- Use a function name, `Class.method`, `path:name` or full node ID. Resolve ambiguity
  with one of the suggested IDs. The CLI exits with status 2 for an unclear target.
- Depth defaults to 2 and ranges from 1 to 4. Only incoming call edges from
  non-test functions and methods participate. For tests, imports and other
  dependencies use `code-intel impact`. For two known endpoints use `code-intel trace`.
- The default 600 estimated tokens allow 2,400 characters, including the final
  newline. The minimum estimate is 200. Actual model tokenization varies.
  A truncation notice counts the omitted callers at that hop. Increase
  `--budget` to continue. The map shows one shortest path per caller.
- Use `--db` for an alternate graph and `--repo` for the corresponding checkout.
  A known commit mismatch emits a warning on stderr. Check uncommitted changes
  separately. The command reads the existing graph and never updates it.

See [decision 0110](decisions/0110-budgeted-caller-paths.md) for the scoring method.
