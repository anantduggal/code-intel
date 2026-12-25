Fixed

- **A caller is no longer said to break for what it hands to a value that the changed function made.** With `const { log } = { log: createLogger("a") }`, a function that calls
  `log("x")` and passes `createLogger` on was told as "will break" once `createLogger` took one argument more. Now only the places that name the function are asked
  what they give it: this one "may not fit". `code-intel pr`, `diff-impact` and `prepush` say so.
