Added

- **A handler that stands in an object is a function of its own.** `app.route({ method: "GET", url: "/orders", handler: async (req) => load(req.id) })`
  is how Fastify's documentation declares a route, and `callers load` named the file. It names the handler now, and the route leads to it: also for
  `handler(req) { ... }`, `{ handler }`, `app.get("/orders", { handler })` and `const route = { ... }; app.route(route)`. So does
  `register({ name: "loadScene", perform: () => ... })` in a project of any kind, where a text beside the function says what it is for.
  Existing graphs are rebuilt once.
