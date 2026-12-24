Fixed

- **Rust follows calls on the result of `.await`.** When a future and its output both have a method
  with the same name, callers now point to the method on the output. Awaiting an async function
  once keeps its declared result, even when that result can be awaited again.
