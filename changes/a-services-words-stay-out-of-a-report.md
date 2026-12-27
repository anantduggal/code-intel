Fixed

- **A review no longer writes a service's own error message into the report.** Where one of several questions to a model failed and the review went on, its text, markdown and JSON had the
  message as it came: it can hold a piece of a key, the name of your organization or an inner address, and a report is posted. So it was with `--draws 2`, `--units`, the fixes of `--quick`,
  the checks, and the default review where Codex ended early. Now the report says that an answer is missing, and the error output has the reason. What a safety check says still stands in the report.
