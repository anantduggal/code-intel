Fixed

- **Rust callers show methods used on function values.** A visible trait implemented for callable
  types can supply the method. A matching argument count gives a possible link because other bounds
  may still exclude the function.
