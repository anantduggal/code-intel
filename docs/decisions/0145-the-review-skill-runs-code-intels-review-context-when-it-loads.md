# 0145. The review skill runs code-intel's review context when it loads

**Status:** Proposed (`integrations/claude-code/skills/review-with-code-intel/SKILL.md`, the `review-context` command
in `code_intel/review/cli.py`).

## Context

A review with code-intel should always start from code-intel's answer for the change: every flag it raises, with its
proof and code. The `review-with-code-intel` skill asked the model to fetch that answer, from its prompt, the
`review_context` tool or the CLI, and the model could skip the step. Installed as a user installs it and run on a
development set, the skill called code-intel in 1 of 17 reviews, and in 5 of 17 with Claude Code's tool search off.

## Decision

- The skill runs `code-intel review-context --format markdown` itself when it is invoked, through Claude Code's
  dynamic context (a line `` !`command` `` in SKILL.md). The output takes that line's place before the model reads the
  skill, so code-intel's answer comes before any step, whether or not the model calls a tool.
- The skill's frontmatter pre-approves that one command (`allowed-tools: Bash(code-intel review-context *)`). A command
  that is not approved, or that fails, aborts the skill's invocation instead of running without the context.
- The command takes no arguments, because Claude Code does not document argument substitution inside it.
  `code-intel review-context` reads RANGE from `CODE_INTEL_REVIEW_RANGE` when none is given. A RANGE on the command
  line wins. Unset, it reviews the uncommitted changes, as before.
- The answer opens with a log line, `code-intel context: ` followed by the context's first line
  (`## CODE-INTEL FLAGS: ...`). If the context is missing, the line is `code-intel context: MISSING` and the review
  says it is invalid. A harness checks either the log line or the context's first line in the transcript.

## Alternatives

- **A stronger instruction to call the tool.** That is what the skill did, and it was skipped 16 times in 17.
- **Keep code-intel's tools loaded rather than deferred** (`alwaysLoad` on the server in `.mcp.json`). That makes the
  tools visible, not used. It is a separate setup question with a context cost, measured on its own.
- **Pass the range as a skill argument inside the command.** Claude Code's documentation does not say that arguments
  are substituted there, so a review could run on the wrong range without any sign.

## Evidence

- `test_review_pack.py::test_the_review_skill_puts_code_intels_review_context_in_front_of_the_model_when_it_loads`.
  The installed skill has the command before step 1 and its pre-approval. Run through the real CLI on a planted change
  that breaks a caller, with the range in the environment, the command exits 0 and its output opens with
  `## CODE-INTEL FLAGS: ` and at least one flag. The skill names both log lines.
- `test_review_pack.py::test_review_context_takes_its_range_from_the_environment_when_none_is_given`: the environment's
  range is used, a RANGE given wins, and unset it reviews the uncommitted changes.
- Both specs failed before this change.

## Consequences

- A review run with the skill always has code-intel's answer in its context, or visibly does not run.
- A harness or a user sets `CODE_INTEL_REVIEW_RANGE` to the change's range (`BASE...HEAD`). Unset on a committed
  branch, the context covers no change, and the skill tells the model to run the command for the change's range first.
- The command needs `code-intel` on PATH where the agent's shell runs, and a context within Claude Code's command
  timeout (2 minutes by default). A first review of a large repository builds two graphs and can take longer. Running
  `code-intel review-context` once beforehand caches them under `.code-intel/review-cache`.
- A policy that turns off skill shell commands (`disableSkillShellExecution`) leaves a note in the context's place,
  and the log line then reads `MISSING`.
