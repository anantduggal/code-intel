Changed

- `code-intel review --backend codex` asks codex the question alone, without code-intel's facts in front of it, and shows
  all it says in one list, in its order. Codex opens the files itself, and names the lines it cites instead of copying
  them: the review puts the code beside each. On 12 practice changes, two runs each, it found as many real problems as
  with the longer question, at about an eighth less. No graph is built for it. A review is a sample: two runs differ. An
  option that needs the graph, such as `--reach`, `--fail-on` or `--checker claude`, works as before.
