Fixed

- **A `code-intel review` that is stopped no longer leaves a model running.** When a CI job with `--draws 2`, `--units` or `--backend claude` was cancelled, the programs that it had
  asked went on, on your account, and their temporary folders stayed. After Ctrl-C the review could wait until every answer was there. Now they end with the review, a question to the
  Anthropic API is given up, and nothing new is asked. The review by Codex as an agent ended its model already; it no longer
  leaves the file with your description of the change behind.
