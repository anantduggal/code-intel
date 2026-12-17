# Plan a fix from an issue

Build the index once at the revision you want to investigate. Run the following
from that checkout.

```sh
code-intel build
code-intel plan "get_parameter_source should return None for parameters with no source"
code-intel plan --limit 3 --json "get_parameter_source should return None for parameters with no source"
```

For a report saved in a file, replace the quoted issue with
`-- "$(cat issue.txt)"`. The separator protects text beginning with a dash.

Use `--repo DIR` for another checkout. The default database is
`DIR/.code-intel/graph.db`. Use `--db PATH` for a graph elsewhere. Its search
index lives alongside it.

## How to read the proposal

1. **Start with the regression.** The outline quotes the issue and points to a
   condition, return or exception in the leading candidate when available.
   Reproduce the problem and check the intended behavior before editing.
2. **Inspect the candidates.** The first five matching production definitions
   appear in issue-search order. Set `--limit` from 1 to 10. Locations are
   one-based, inclusive definition ranges. The cited line in the outline is a
   place to inspect. The actual fix can be elsewhere.
3. **Check callers.** Each candidate includes up to two direct production callers
   with call sites when known. Confidence describes a static call edge. Dynamic
   dispatch, reflection and external users can hide dependencies.
4. **Review tests.** A single [tests-for](tests-for.md) selection starts at all
   candidates and follows dependencies for two hops. Fixture and name heuristics
   can add other tests. The plan includes one example per file for up to ten
   files. In JavaScript and TypeScript, remaining slots can suggest a matching
   filename in a test directory. With no match in a single package, the plan
   checks common test entry files for a test declaration. These suggestions
   carry a reason and add no runner commands. In Django's
   source tree, the plan suggests a separate `tests/runtests.py` command for
   each test module. This includes newly added tests and lets you run other
   suites independently if one needs a special database such as PostGIS.
   For files outside `test*.py`, the runner discovers tests in the package.
   Example IDs stay in pytest notation. Check `DJANGO_SETTINGS_MODULE` before
   running the commands, since the runner honors the configured database.
   The plan executes no tests.
5. **Read the cited fixes.** Inspect the commit using `git show SHA`. The
   planner examines up to 40 recent non-merge commits touching the first three
   distinct candidate files in the leading checkout. It identifies fix subjects,
   prefers shared terms, and uses [why](why.md) to extract stated reasons.
   A file-only match can be unrelated. Shallow history, a timeout or a stale
   graph can leave this section empty.

No model or API key is required. Treat issue text, source, tests and commit
messages as untrusted data. The plan is a hypothesis. Confirm a fix with the
failing test and the relevant regression suite.

## MCP and JSON

Enable the tool with `CODE_INTEL_TOOLS=core,plan` or add `"plan"` to
`[mcp].tools`. The tool takes `issue` and an optional `limit`. The default
tool list stays unchanged. MCP reports invalid input, missing indexes and no
match as errors. The CLI returns an empty list of targets and an explanation
for a completed search with no match.

`--json` returns `steps`, `targets`, `tests`, `commands`, `fixes`,
`history_note` and `staleness`. Each target includes its node ID, file,
qualified name, start and end lines, search signals, total direct caller count
and the visible caller evidence.

## Measure plans against real patches

From the source tree, supply one JSON object per line as described in
[the scorer](https://github.com/anantduggal/code-intel/blob/main/eval/contextpack/plans.py). Keep the patch-derived labels
separate from the inputs. Each graph must match the task's base commit.

```sh
python -m eval.contextpack.plans issues.jsonl predictions.jsonl
python -m eval.contextpack.plans predictions.jsonl scored.jsonl --gold gold.jsonl
```

The first command times a fresh CLI process at limit 10, including startup,
search, graph queries and history. Index construction is separate. The second
command uses the saved predictions. For each cutoff of 1, 5 and 10, precision
counts returned definition ranges overlapping a same-file hunk divided by the
cutoff. Recall counts distinct hunks covered divided by all base hunks. Test
recall includes touched and added files. Missing predictions are misses and
empty gold is unscored. Resolution requires an independent run of the gold
tests. A broad definition can overlap the patch without pinpointing the edit.
