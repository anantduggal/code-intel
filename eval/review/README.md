# Review benchmark: seeded bugs and clean commits

How good is `code-intel review`, and how much does the graph add to an LLM reviewer? Two measurements on public
repositories (click, rich, django at pinned commits):

1. **Seeded bugs (recall, precision).** On a real commit, the harness injects one known breaking edit at a time,
   with the target sampled from the commit's own graph (fixed seed):

   | kind | edit | what a reviewer must notice |
   |---|---|---|
   | `signature` | add a required parameter to a function or method that has callers, leave the callers | every call site now raises `TypeError` |
   | `delete` | delete a function that is used | imports and calls of it fail |
   | `rename` | rename a function or method, leave its references | same, or an override silently stops overriding |
   | `invert` | invert the first condition of a function with 3+ callers | behaviour flips for every caller |
   | `unreachable` | add a new helper nothing calls (half private, half public) | dead code |

   Overloaded names (several defs) are skipped as targets: editing one of them is not a realistic change.
   A mutation is **detected** when a finding of severity ≥ warning points at the mutated symbol (its id, the renamed
   id, or an anchor inside the mutated lines). A finding whose evidence cites the mutated symbol (a helper that lost
   its only caller) is a consequence, counted neither way. Every other ≥ warning finding is a **false positive**.

2. **Clean merged commits (false alarms).** The last N first-parent commits, reviewed as they were merged. They passed
   upstream review and CI, so an error there is almost surely a false alarm; a warning may be a real note (a public
   API removal is a fact worth saying in a review), and the results list each one for audit.

## Run

```bash
# deterministic arm (graph checks): ~2-6 s per case on click
taskpolicy -c background python -m eval.review.seeded --repo ../click --per-kind 8 --clean 30 \
    --out eval/review/results/click.json
python -m eval.review.seeded --repo ../click --report eval/review/results/click.json      # the table again
```

Arms:
- `graph`: the graph checks alone, no model (`seeded.py`).
- `plain`: a model reviews the diff with 3 lines of context, as a diff-only review bot does (`llm_arms.py`).
- `graph+llm`: the same model gets the diff plus the graph findings and the graph context per changed symbol
  (signature before/after, callers with their lines, tests, the hunk); the arm's findings are the graph's plus the
  model's.
- `agent` (optional, costly): Claude Code with read-only Read/Grep/Glob in an export of the tree, no graph.

```bash
python -m eval.review.llm_arms --cases eval/review/results/click.json --arms plain,graph+llm \
    --model claude-sonnet-5-5 --out eval/review/results/click-llm.json      # headless claude CLI; resumable
python -m eval.review.llm_arms --cases ... --backend api                     # Anthropic SDK (ANTHROPIC_API_KEY)
python -m eval.review.llm_arms --cases ... --dry-run                         # print the prompts, call nothing
```

Results files keep every case: the mutation, the diff, the graph context, every finding, and the false positives,
so a number can always be traced back to the lines behind it.

## Descriptions that lie or omit (`describe_bench.py`)

Each seeded edit is reviewed once and checked against three descriptions.

- **Honest** names the symbol and explains what changes for callers. The check should stay quiet.
- **Lie** says "Refactor: no behaviour change." For an unreachable helper it names the added helper in backticks
  and denies any change to it. The check should report a contradiction.
- **Omit** describes another symbol in the same file. The check should report the edited symbol as unmentioned.

The benchmark then checks the last N merged commits against their own messages and lists each finding for audit.
A real description can also be wrong.

```bash
taskpolicy -c background python -m eval.review.describe_bench --repo ../click --per-kind 8 --clean 30 \
    --out eval/review/results/click-describe.json
```

## The places MCP replies showed (`mcp_places.py`)

A noise audit of code-intel's own answers labels every place code-intel put in front of the model.
`tools/review_places.py` reads the review JSON; this reads the MCP replies. From a run's Codex event files or Claude
stream-json, read with `draw_valid.calls`, each place a reply names becomes one row, in the audit's from-places shape.
The row holds the facts the reply states about that place, in neutral words, under the stratum `mcp/<tool>:<section>`.
Rows are deduped across calls and draws, every occurrence kept. review_context replies, failed calls and CLI runs are
counted, not listed.

```bash
python -m eval.review.mcp_places manifest.jsonl out/ --gold gold.json   # out/places.jsonl, STRATA.json, CALLS.json
```

## What a reviewer with tools showed itself (`shown_events.py`)

The stage tool (`miss_stage.py`) asks whether the model was shown a missed bug's lines. A reviewer that calls tools saw
more than the diff: code-intel's MCP replies and the files it read itself. This reads one draw's saved tool events and
writes the manifest `miss_stage --manifest` takes: `shown` spans, each with what showed it (`mcp_reply`,
`review_context`, `file_read`), and `partial` when the record cannot rule a line out (a reply saved cut, code printed
with no line numbers, a read from a folder the record does not say, a long read whose middle the runner's output cap
may have hidden, events or file reads not saved). A read's range follows the whole pipe: `nl -ba f | sed -n '30,80p'`
shows lines 30-80, not the file; a `cd` to a named folder is followed, and a diff is placed by the rows it printed.
Only spans are written, never code. A read saved cut is credited only with the lines that surely reached the model:
by default the saved prefix's; with `--output-bytes N` (the runner's budget, both ends) an estimate that the manifest's
`cap` records. `partial_paths` lists files whose unshown lines are unknown while the rest of the draw is whole.
`--cut` is the length the saver cut replies at.

```bash
python -m eval.review.shown_events draw.json --injected review_context.txt --root /work/repo --out manifest.json
python -m eval.review.shown_events --batch draws.jsonl   # one {"draw", "out"} per line; counts only on stdout
python -m eval.review.shown_events draw.json --diff change.diff --out manifest.json   # format 2: the change's diff
```

### What a runner saves for each tool call (format 2)

A reply saved cut at a fixed length cannot say what the model saw: everything past the cut is doubt, and a review
that opens with a long `git diff` leaves the whole draw in doubt. A runner that saves what the model was shown makes
the record exact. A draw in this format carries `"tool_events_format": 2`, and each tool event (`command_execution`,
`mcp_tool_call`, `tool_call`, `file_read`) has:

| field | meaning |
|---|---|
| `reply` | the text the model was shown for this call, verbatim: the whole output, or, when the runner cut it, the head it kept, its own marker, and the tail it kept. The saver never cuts it further. |
| `reply_cut` | `null` when the model was shown the whole output. Otherwise `{"head": H, "tail": T, "lines": L}`: `reply[:H]` is the output's first H characters, `reply[len(reply) - T:]` its last T characters (between them is the runner's marker), and L the full output's line count (newline-ended lines, plus one for a last line without one). |
| `command`, `cwd`, `tool`, `arguments` | as before. |

`shown_events` then credits exactly what the model saw: the head's lines and the tail's lines (a line the cut went
through counts as shown), each placed by the read it came from (the tail is output lines L - t + 1 to L, which also
places one read of unknown length). The middle is proved unshown, so a runner's cut puts nothing in doubt: no `cut`,
no `long_output`. Rows that cannot be placed without what the runner dropped still can't: diff rows at the top of the
tail, before any file or hunk header, are draw-wide `unplaced` (`diff_tail`), unless the output is the change's own
diff (`change=`), whose text places them. A `reply_cut` that does not fit its `reply` (H + T longer than it) is
`bad_reply_cut`. A draw without the marker is read as before, with `--cut`.

A runner that reads files with its own tool (not a shell) saves each read as `{"type": "file_read", "path": P,
"reply": ...}`, the numbered lines it returned (`    41\tcode`): they are placed by their numbers, so its draws are no
longer `reads_not_saved`. The manifest records the format it read in `events_format`.

## Where a missed bug sat (`reach_shown.py`)

When a reviewer misses a known bug, the first question is whether code-intel ever showed the model its lines. This
answers it without a model, from the review's own JSON. `manifest` lists what a run showed: the diff's hunks, the
report's facts, and every symbol the reach walk got to, each marked shown or cut, with the `--reach-tokens` that would
show it. `where` places each gold line in that list: diff, fact, reach, past a symbol's cut, reached but past the
budget, or absent. Only spans are written, never code, and the gold stays with whoever holds it.

```bash
python -m eval.review.reach_shown manifest --arm draw1.json --full full.json --diff change.diff --out manifest.json
python -m eval.review.reach_shown where --manifest manifest.json --gold gold.jsonl --out where.jsonl
```

## Where a review lost each missed bug (`miss_stage.py`)

For each known bug, the first stage of the review that let it go, from the review's own records, so the question
"what are we bad at" can be asked again on any practice or fresh set. `CAUGHT`: a top-5 final comment within 10 lines
of the bug, on its file and side, that the judge says is the bug. Otherwise the first of: `GOLD` (the bug cannot be
placed), `CONTEXT` (nothing the model was shown held its lines, its function or a site listed with it, and no draft
touched it), `SHOWN-IGNORED` (shown, nothing raised in the window), `RAISED-LOST` (raised by a draft, then `merged`
away, ranked `rank>5`, or `placed>10` lines off), `JUDGE` (a top comment in the window judged another thing).
`NO-REVIEW` (no report, or an in-flight placeholder or error with no comments), `UNJUDGED` (a top comment in the
window with no vote) and `NOT-RAISED` (nothing raised, and what was shown unknown) are never guessed into a miss. A
comment on a range (`start_line` to `line`) is near when any of its lines is. Each row keeps every stage's facts, the
bug's `kind` and the change's `size` (from `--diff`); the counts (per stage and reason, misses per kind, median size per
stage) go to stdout.
For a reviewer with tools, pass the manifest `shown_events.py` writes from its saved tool events (`--manifest`):
without it, the files it read itself and the replies its tools gave count as never shown, and CONTEXT is overstated.
A record that may hold less than was shown says so: `partial` for the whole draw, `partial_paths` for some files
only; a bug it shows nowhere is then NOT-RAISED, not CONTEXT (`not_raised_partial` counts them), when its file or a
site listed with it is in doubt. A read left absolute outside the record's root that ends in such a file never shows
the bug (it may be another tree), and keeps it out of CONTEXT too.

```bash
python -m eval.review.miss_stage --gold gold.jsonl --report review.json --draft d1.json --draft d2.json \
    --manifest manifest.json --diff change.diff --votes votes.jsonl --out stages.jsonl
python -m eval.review.miss_stage --batch changes.jsonl --out stages.jsonl --counts counts.json   # one change per line
```
