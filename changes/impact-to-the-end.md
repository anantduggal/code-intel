Changed

- **`impact` searches to the end.** It stopped after 3 calls: the numbers in its first line were too low, and a test four
  calls away was not among the tests to run. It now follows every caller of a caller, in the terminal and over MCP.
  `--depth` and `max_depth` still stop it earlier, and the answer then says so.
  **A dependent has the certainty of its best path everywhere.** A surer path that was found later counted for that symbol
  alone, not for those that depend on it.
