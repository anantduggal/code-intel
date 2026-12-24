Fixed

- **A review of a TypeScript change no longer takes a name for a use of a function that happens to be called the same.** For a changed
  function in an object, as `cancel` in `{ cancel: () => ... }`, the lines that name it outside the change are put beside it for the
  model. A field `cancel` of a type and a key `cancel` of another object stood there as well, and took the room of real calls. Now
  only what is read off an object counts: `x.cancel`, `x["cancel"]`, `{ cancel } = x`. And where a function reads the object by a key
  that it is given, `run = (key) => book[key]()`, a line that hands it the key, `run("cancel")`, is shown.
