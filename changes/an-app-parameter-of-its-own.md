Fixed

- **Fastify: each plugin has its own prefix, whatever its parameter is called.** Two plugins of one file, both with a parameter `app`, had each
  other's routes, as certain; one whose parameter has the name of the app lost its prefix; one that is written in the call,
  `app.register(async (api) => { ... }, { prefix: "/v1" })`, had none. Existing graphs are rebuilt once.
