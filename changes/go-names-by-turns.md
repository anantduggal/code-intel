Fixed

- **A Go project whose type names stand for each other on two systems can be built.** With `type Shop Rate` in a file for Linux and
  `type Rate Shop` in one for Windows, `code-intel build` ended with "maximum recursion depth exceeded" and wrote no graph.
