Fixed

- **A page that sets an address only sometimes is no longer certain to ask for that one alone.** With `let base; if (beta) base = "/v2"; send("/orders", { base })`,
  where `send` has `base = "/api"` as its default, the link went to `/v2/orders` as certain, and nobody was found to ask for `/api/orders`. Every route
  that ends so is named as possible again. The same for a variable of another file, for one that is `null`, `undefined` or empty, and for a key that an
  object does not begin with. What has a value on every way is read as before. Existing graphs are rebuilt once.
