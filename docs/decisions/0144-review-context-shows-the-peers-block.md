# 0144. The review context an agent reads shows the change's peers and contracts

**Status:** Proposed (`code_intel/review/review_context.py`, the `review-context` command in
`code_intel/review/cli.py`).

## Context

`code-intel review --peers` shows a model facts that live outside the diff. These are the contracts of the
repository's functions the change calls, how other code calls them, and the other code that reads or writes the data
the change touches. The review puts that block in its own prompts: the whole-change reach context, each unit's prompt
and each finding's verify evidence.

An agent reviewing a change in Claude Code or Codex does not read those prompts. Its review skill and the review rule
`code-intel setup --review` writes tell it to run `code-intel review-context BASE...HEAD --format markdown`. `code-intel
serve --review-context` serves the review_context tool from that command's `--all` output. None of those carried the
block, so an agent got the flags but not the facts the block exists to show.

## Decision

`code-intel review-context` gains `--peers/--no-peers`, off by default as in `code-intel review` until a paired A/B
decides the default for both. With `--peers`:

- the JSON gains a `peers` key: the block's text, or `""` when it found nothing;
- the markdown shows the block after the flags, under the block's own heading raised to `##`, so there is one
  heading. The place each row starts with is written `(path:line)`, as every other site of the answer, so a relay
  that keeps the sites a reply showed keeps these too. The JSON keeps the builder's rows as they are;
- `--all` writes the block once, and the review_context tool's answers built from that file carry it.

The block comes with the whole answer, not with one flag's page (`--flag`), which would repeat it on every page.
Without `--peers` the key and the section are left out, so the output is byte for byte what it was.

The library function `review_context.build` takes `peers=False` by default. The review's own whole-change prompt
calls it too, and already shows the block in its reach context, so turning it on there would show the block twice.

## Alternatives

- **A separate `peers-context` command or tool.** An agent would have to know to call it, and the review rule and
  skill would grow a second step. The answer the agent already reads is where the block is seen.
- **The block inside the flags' token budget.** The block has its own caps (about 1.4k tokens for contracts and
  siblings, 1.2k for fields), the same as in the review's prompts. Fitting it against the flags would make a long list
  of flags push out the facts the block exists to show.
- **On in `build` for every caller.** The whole-change prompt would show the block twice.

## Evidence

- `code_intel/tests/test_review_peers.py::test_review_context_shows_the_block_after_the_flags_and_the_off_arm_shows_what_it_showed_before`
  plants a change that calls a function that can return None and reads a field a job writes. With `--peers`, the
  JSON's `peers` and the markdown's last section show both, and the markdown's row places parse as sites (the
  pattern the review's tool relay uses). The default and `--no-peers` answers are the `--peers` one without the key
  (timings aside), and their markdown ends where the block starts. A `--flag` page has no block. An answer built from
  the `--all` file has the block, and a flag's page built from it does not. Without the `(path:line)` wrapping, the
  spec fails.
- Byte comparison on the same planted repository, against the commit before this change: `code-intel review-context
  HEAD~1..HEAD`, with the default and with `--no-peers`, gives the same JSON (timings removed) and the same markdown,
  byte for byte.

## Consequences

- With `--peers`, an agent reviewing with code-intel sees the same peers block as `code-intel review --peers` puts in
  front of its own model. The A/B that decides `review`'s default decides this one too; measuring whether the block
  helps an agent is a separate paired run.
- The answer grows by the block's size (up to about 2.6k tokens) on a change that calls the repository's functions or
  touches shared data, and only with `--peers`.
- A key added to the `code-intel.review-context/1` JSON. Readers that ignore unknown keys are unaffected, so the
  schema name stays.
