Fixed

- **`code-intel review --fail-on high` with Codex ends with 1 where code-intel's own checks prove an error and the agent gave no answer to it.** The error stood in a note, "noticed by the graph, not checked", and the command ended with 0. A line on stderr names it. An error that the agent took back with a line of the project does not count, as before.
