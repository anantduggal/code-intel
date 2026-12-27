Fixed

- **A review by Codex gets far more of the lines that used a constant which the change takes away, in TypeScript and Rust too.** There the graph has no link from such a constant to those who use it. When the agent asked who used it, it
  was shown at most 60 lines with the name, and which files have the rest. It gets up to 20,000 characters of these lines now, as for a function that is gone, and so for a field or a key whose name nothing else has; above that lines of
  as many files as fit, and how to get the rest.
