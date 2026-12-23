Fixed

- **A call through a variable leads to what the variable holds at that place.** After `run = first`, `run()`, `run = second`, `run()` both
  calls were linked to `second`, with certainty, and `first` had no caller. Each call has its own link now. Where a branch, a loop or a
  parameter leaves several choices, there is a link to each function that is named there, marked as possible. And a name that a `match`, a
  `with` or a `del` binds in a function is the function's own: a call of it is no longer linked to a function of that name elsewhere in the
  file.
