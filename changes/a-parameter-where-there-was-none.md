Fixed

- **`diff-impact` no longer ends with an error where a function that took nothing takes a parameter now and a call gives one already.** `list()` became
  `list(n: number)`, and `list(1)` stood in another file: `IndexError`, and no answer at all. A call in JavaScript that gave more than the function
  took is told as "may not fit": the argument had no parameter before, and has one now.
