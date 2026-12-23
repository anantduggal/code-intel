Changed

- **`code-intel review --description FILE` leaves out what the author names and accepts.** Once the review has found its issues, the model
  is asked for each whether the pull request's text names this very consequence and accepts it. Such an issue stands under "Left out", with
  its grade and the author's words, and the first line counts it. The search itself never reads the text, so it finds the same with and
  without it, unless a prompt of your own has `{description}` in it. A review by Codex alone stays one with `--description`, and so it no
  longer checks the text against the graph; with `--reach` it does. Where the text and the change do not agree, the text and markdown output
  say so now, as the JSON did.
