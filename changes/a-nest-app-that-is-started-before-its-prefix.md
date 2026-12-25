Fixed

- **NestJS: a prefix that is set after the app may be started already is not certain.** With `if (process.env.JOBS) { await app.listen(1); return }`
  above `app.setGlobalPrefix("api")` a route stood at `/api/guests/me` alone, though in that case Nest serves it at `/guests/me`. An `exclude` that
  is cut out of a text with `ROUTE.substring(7, 1)`, the larger number first, is read as JavaScript reads it. Existing graphs are rebuilt once.
