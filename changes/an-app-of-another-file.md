Fixed

- **Express, Fastify, Hono: an app or a router that comes from elsewhere is followed to where it is made.** A router behind
  `export default Router().use("/api", api)`, a plugin of `import * as routes from "./routes"` and one that a function or a class makes had an address
  whose front nobody knew, so who asks for the route was a guess; they have the whole address now. A route on `import { app } from "./app"`, on
  `this.app` or on what `createApp()` gives was missing and is found. Existing graphs are rebuilt once.
