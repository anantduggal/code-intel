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

The arm measured here is `graph`: the graph checks alone, no model. Each case keeps its diff and the graph
context per changed symbol, so the same cases can be given to a model reviewer, with and without that context
(the next step).

Results files keep every case: the mutation, the diff, the graph context, every finding, and the false positives,
so a number can always be traced back to the lines behind it.

## Descriptions that lie or omit (`describe_bench.py`)

The same seeded edits, each reviewed once and then checked against three descriptions: **honest** (names the
symbol and what changes for its callers; the check should stay quiet), **lie** ("Refactor: no behaviour change.",
or "Docs only." for the unreachable helper; the check should report a contradiction) and **omit** (describes another
symbol of the same file; the check should report the edited symbol as unmentioned). Then the last N merged commits
are checked against their own commit messages, and every finding is listed for audit, since a real description can
really be wrong.

```bash
taskpolicy -c background python -m eval.review.describe_bench --repo ../click --per-kind 8 --clean 30 \
    --out eval/review/results/click-describe.json
```

