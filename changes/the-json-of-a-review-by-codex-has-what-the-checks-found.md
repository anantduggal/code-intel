Fixed

- **The JSON of a review by Codex with the code graph has what code-intel's own checks found.** `findings`, `changed_symbols`, `tests_to_run`, `units` and `facts` were empty and `summary.verdict` said `no-blocking-findings`, also where the graph was certain of an error.
  Where there is no graph, as with `--quick`, they are absent now, and a note says so, for it is not known what the checks would find.
