Fixed

- **Express, Fastify, Hono, Nest: a route whose path is put together of constants is found.** `` app.use(`${API}/orders`, orders) `` stood in the
  graph at `/latest`, as certain, and `app.get(API + "/orders", list)` not at all. Templates, `+`, constants of the file or of another, members of
  a constant object and lists of paths are read now, by the same reader as the address of a request. What only the run knows, as
  `process.env.BASE`, and a key that some file writes into, `SHOP.api = process.env.API`, leave the route with the end that is known, marked
  `prefix_dynamic`. Constants, routers and handlers are found behind a file that hands them on, `export * from "./orders"`, too. Existing graphs
  are rebuilt once.
