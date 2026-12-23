Added

- **Frontend requests lead to the backend, in any TypeScript project.** Until now they were found in one folder layout only
  (`packages/app/src/api`), for a client named `request` and for `fetchEventSource`. Now a request is known by where its function comes from: `fetch` and the
  other requests of the platform and of node, or a known client through its import (axios, ky, got, ofetch, undici, node-fetch,
  cross-fetch, superagent, fetch-event-source). Constants and the base address of `axios.create` are followed through files.
  The function that sends a request `CALLS` the route's handler, so `callers`, `impact` and `trace` of a handler show the
  frontend that depends on it. What cannot be read gives a possible link at 0.6. `api_surface` takes any file as `module`,
  and names the packages that are given an address but are not known as clients.
  The settings `[api_clients]`, `[typescript]`, `[community]` and `[coupling]` of `.code-intel.toml` did nothing and are gone.
