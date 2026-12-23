Changed

- **`code-intel review` without `--backend` goes to Codex where you are logged in there.** Until now it went to Claude,
  and without Claude it stopped. If you have both logins, your changes now go to OpenAI instead of Anthropic.
  `--backend api` (with a key) or `--backend claude` (the CLI) has Claude review them and, as before, Codex check the issues where
  it is installed; with `--checker none` too, only Claude gets them. Before anything is sent, a line on stderr names
  each model that gets the change and its company, the ones that check the issues too. A review with an option that
  needs the graph, a severity or a second answer, such as `--fail-on`, goes to Claude as before, and to Codex only where
  there is no Claude; one with `--model` alone is reviewed by Claude, as before. If your Codex login no longer works,
  the review stops and says so; `--backend claude` or `--backend api` runs it as before. A `--checker` that cannot
  check the review is refused before anything is sent, also with `--units-only`.
