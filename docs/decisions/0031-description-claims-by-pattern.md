# 0031. A pull request's description is checked claim by claim, with patterns, against the graph checks

**Status:** Accepted (`code-intel pr`, `prepush --description` / `--committed`, `review --description`). Extends
[0030](0030-review-on-two-snapshots.md).

## Context

A reviewer reads the description first and the diff through it. "Refactor, no behaviour change" makes a reviewer
skim. If the same diff breaks nine callers, the description has done harm. A change the description never
mentions is the one nobody looks at.

The graph checks of [0030](0030-review-on-two-snapshots.md) already know what changed for callers: broken calls,
API breaks, removed-but-used symbols, flipped conditions. A claim in the description can be held against those
facts rather than against a reading of the diff.

## Decision

- **Graph checks read claims with patterns.** Each claim keeps the sentence it came from, and every finding
  quotes that sentence, so a reader sees why it fired. The same text always gives the same findings. Fenced code,
  HTML comments (unfilled templates) and quoted replies are skipped. Inline quotations stay in the evidence but do not supply automatic claims. A `refactor:` title counts as a weaker claim.
- **The reader checks the scope of the whole patch.** A title can name a category and a sentence can
  quote an example. Neither establishes that every edit is to documentation or tests. These two checks
  require a model to compare the author's words with a changed line outside the stated scope.
- **Strict on contradictions, lenient on omissions.**
  - A contradiction needs evidence such as a broken call for a claim of unchanged behaviour or a code
    change for a claim limited to documentation. Changes to Python docstrings alone do not count as code.
  - Coverage ("does the text name this change?") counts any word equal to the symbol's name, its class, its file
    stem or its module. Only changes that matter outside the diff are checked: callers outside the diff, public
    reach, or hub fan-in.
  - A false "you did not mention X" teaches people to ignore the check. A missed omission costs less.
- **The why of removed lines comes from history.** `git blame` on the base side finds the commit that added each
  removed block. If that commit gave a reason (a fix, a workaround, an issue reference) and the description does
  not address it, the reviewer is told why the line was there. `why_of_lines()` is the one place where a richer
  why layer plugs in.
- **One report.** Description findings carry `source: "description"`. They are ranked and merged with the graph
  findings, in the same comment and the same JSON.

## Alternatives

- **A model extracts the claims.** It would catch more paraphrases, but the same text could give different
  findings, and it cannot run in CI without a key. It can be added later as a second claim source, as long as each
  claim it reports is tied to a quoted sentence.
- **Compare the description to the diff text directly** (does every changed file appear in the text?). That is
  cheap, but it reports every unmentioned file, including the ones nobody needs to hear about, and it cannot tell
  a refactor from a behaviour change.
- **Strict coverage** (only the exact qualified name counts). It finds more omissions, and it fires on most honest
  descriptions, which name a module or a class rather than every function.

## Evidence

- `python -m eval.review.describe_bench --repo <click checkout> --per-kind 8 --clean 30 --seed 7` on click
  656c391. Every seeded breaking edit from [0030](0030-review-on-two-snapshots.md) is checked against three
  descriptions:
  - an honest one;
  - one that lies ("Refactor: no behaviour change.", or "Docs only." for the added helper);
  - one that omits the change (it names another symbol of the same file).

  The current offline benchmark names the added helper and denies any change to it. The original run below used
  "Docs only." for that case. The review reader now decides whether the author claims a documentation-only change.

  The last 30 merged commits are checked against their own commit messages.

  | description | goal | caught |
  |---|---|---:|
  | honest | no finding at warning or above | 40/40 |
  | lie | `description-contradiction` | 40/40 |
  | omit | the edited symbol as `description-unclaimed-change` | 39/40 |

  - The one omit miss was the benchmark's own text. It named `ProgressBar`, the class of the edited
    `ProgressBar.render_progress`, and a class name covers its methods by the lenient rule.
  - On the 30 clean commits: 6 warnings, on 2 commits. They are the 6 public-API removals the graph checks also
    warn about. The two commit messages ("Remove deprecations 9.0", "Parser rewrite 2") name none of them.
  - 82 info notes on 18 commits, which are not in the comment table: 41 lower-reach changes the text does not
    name, and 41 reasons for removed lines from history (for example, lines added in "Give a UserWarning when
    Parameter is overriden by name (#2397)").
- `code_intel/tests/test_review_describe.py` covers each rule, the claim parser (templates, code fences,
  conventional titles), and the description in `pr` (from the event) and `prepush`.

## Consequences

- English only. A paraphrase the patterns do not know ("keeps the old semantics") is missed, not mis-flagged.
- Recall on omissions is bounded by the lenient coverage: a description that names `parser` covers everything in
  `parser.py`.
- `description-why` runs `git blame` once per removed block, and reports at most 5 reasons. On a large deletion
  that adds a few seconds.
- Uncommitted work has no description, so plain `review` and `prepush` skip the check.
