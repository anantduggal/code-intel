Fixed

- **`code-intel review --help` says what a review does today.** It said that Codex reads the files itself and is asked once, and that every review checks each issue against the graph and names a fix. A review by Codex with the code graph is an agent that
  searches it; its issues are shown as it says them, and it is asked for no fix. The help names the options that keep the agent; any other one takes it away, also a harmless one such as `--min-severity`. What `--checker`, `--min-severity`, `--max-findings`, `--max-issues`, `--draws`, `--fail-on`, `--units` and others do is said as it is, too.
