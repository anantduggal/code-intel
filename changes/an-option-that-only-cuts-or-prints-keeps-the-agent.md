Fixed

- **`--min-severity`, `--max-findings`, `--flags-last`, `--rules-off` and `--context` no longer take the agent away from a review by Codex**, and neither does any other option but `--model` that is typed at its default (for `--draws` that is 1 here, for `--checker` none). Each of them gave the review without the agent, and nothing said so.
  An option that asks for another review, such as `--reach`, `--draws 2` or `--fail-on major`, still gives it, and with a codex login a line on stderr names the option. With `--rules-off` the agent does not get that rule's findings to check, and can still find the same in the graph.
