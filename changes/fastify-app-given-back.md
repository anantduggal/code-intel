Fixed

- **The routes of a Fastify server with a type provider are found.** `app.withTypeProvider<Zod>().get("/orders", …)`, also where the app gets it when
  it is made, a chain behind `register` or another route, and a plug-in that is declared as `FastifyPluginAsync` had no route: `callers` and `impact`
  of a handler did not name it, and no request led there.
