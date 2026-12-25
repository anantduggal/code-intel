Fixed

- **NestJS: a controller belongs to the apps that import it, not to the nearest `package.json`.** With the app in `apps/api`, its
  `setGlobalPrefix("api")` and the controllers in `libs/guests`, a route stood at `/guests/me`, as certain, and no page's request to `/api/guests/me`
  reached it; of two apps in one package neither had its prefix. Each app that imports a controller has its route now, at the address that it
  serves, and `exclude` is read as Nest reads it, as a pattern. Existing graphs are rebuilt once.
