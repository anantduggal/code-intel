Fixed

- **A review that OpenAI's safety check ends says that the change has no review, and what to do.** It said "No issues found in what was read; the review is incomplete" and "code-intel checks only (no model)", and passed on "try rephrasing
  your request" for a question that was not the user's; `--quick`, `--plain` and `--units-only` printed nothing at all, not even with `--format json`. Now the first line is "This change has no review", and below it stand that OpenAI's safety check, or that of the service
  in your Codex config, ended the run, that a second run can go through, or Claude can read the change where it is installed or has a key, and the words that Codex passes on. Text, Markdown and JSON say the same. The first line is the same where the model gave no answer for
  another reason. Still `incomplete`, still exit 2, and what was handed in before the end is still shown. With `--units` a function that the check stopped is not sent again (it was, up to
  four times), and a note gives the whole reason, also where only one of its
  two readings was stopped. In the JSON, `problems` says "the model gave no answer: ..." and no longer "so nobody has read this change".
