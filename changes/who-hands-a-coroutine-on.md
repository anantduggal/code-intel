Fixed

- **When a function becomes `async`, the review names the line that forgets to await it**, not a plain function in between that only
  returns the result to callers who do await it.
