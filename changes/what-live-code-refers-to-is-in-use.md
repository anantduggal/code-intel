Fixed
- **A symbol that live code only refers to is not reported as dead.** A constant that a function in use reads, or a function
  that is only passed on, was reported dead, though the graph has a link from its reader. Existing graphs are rebuilt once.
