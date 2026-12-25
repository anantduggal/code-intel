Fixed

- **NestJS: a route has its version and the path of its module.** With `app.enableVersioning()` or `RouterModule.register([...])` a route stood at
  `/orders/latest`, as certain, that Nest serves at `/api/v1/admin/orders/latest`, so no page's request reached it. Both parts are read where Nest
  puts them; what cannot be read leaves the end that is known, marked `prefix_dynamic`. An optional part, `{/:lang}`,
  serves two routes, with it and without. Existing graphs are rebuilt once.
