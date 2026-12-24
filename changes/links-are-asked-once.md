Changed

- **A review looks for the callers of a symbol once.** It goes back from each changed symbol to the tests that run it, and symbols that
  changed together have many callers in common: the links into each were read anew every time. The report is the same.
