Fixed

- **A request whose options may change after they were written is no longer linked as certain:** with `const init = { headers }` and
  `init.method = "POST"` below it, `fetch("/items", init)` was linked to the route for GET. Now both routes are possible. The same goes for
  options, base addresses and paths in an object that is handed to another function.
