Changed

- A build and an update look for the routes of Express, Hono, koa-router and Fastify once. They read each TypeScript file
  for them twice, to find the routes and again to find dead code.
