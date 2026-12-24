Fixed

- **A route whose function is written in place has a handler:** `app.get("/items", (req, res) => …)`, the usual way in Express, Hono and
  Fastify. `callers`, `impact` and `trace` of it show the frontend that calls it.
