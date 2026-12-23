Fixed

- **A frontend call links to its route when the two are written differently.** Only addresses that begin with `/v1/` or
  `/v2/` were linked, and only to a route whose path was the same text. Now `/api/items` is too, `/items/` for `/items`, and a
  route that serves every method. Where part of the address or of the route could not be read, up to three routes are linked
  at 0.6. An unread base address before a `/v1/` path was partly taken for nothing and gave 0.95 or 0.85; it gives 0.6 now.
  A call that names another host is not linked. Addresses put together with `+` are read in `request` calls as well. Tests
  that request a route use the same rule as before, now shared. Existing graphs are rebuilt once, by the next build
  or update. The docs said that calls made with `fetch` and `axios` are linked: they are not yet, only one frontend layout
  is read, and `impact` does not follow these links. The docs now say so.
