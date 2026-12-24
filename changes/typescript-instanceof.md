Fixed

- **A call behind `instanceof` is linked in TypeScript and JavaScript.** In `if (c instanceof Box) c.open()`, and behind
  `if (!(c instanceof Box)) return`, `c` has the class that the code has asked for, so `callers` and `impact` of `Box.open` name this call.
  Before, it was left out where the declared type of `c` says less. Where a type is written that code-intel does not read, the call is a possible one.
  Existing graphs are rebuilt once.
