Fixed

- **`code-intel review --backend codex --graph-tools` could ask the model before the graph tools were up.** codex does not
  wait for a tool server that starts slowly, as it does on a busy machine, nor for one that does not start. The review then
  ran without the graph and did not say so. Now codex waits, and without the tools the review stops with the reason.
