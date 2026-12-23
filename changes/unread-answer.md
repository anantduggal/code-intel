Fixed

- **An answer that cannot be read is no longer taken for a clean review.** When the model's answer was cut off, was plain
  prose or held no list of issues, `code-intel review` said "No issues found" and ended with 0, also with `--fail-on`.
  Now it ends with 2 and shows how the answer ended. An empty list is still an answer: the model found nothing. The same holds
  for the older `--llm` pass, also when the answer reached its length limit.
