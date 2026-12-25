Fixed

- **A page that sets an address only sometimes asks for the default, too.** With `let base; if (beta) base = "/v2"; send("/orders", { base })`, where `send`
  has `base = "/api"` as its default, the link went to `/v2/orders` alone, as certain, and nobody was found to ask for `/api/orders`. Both are named
  now, each as possible: also with `undefined` or `null` written out, with `??` and `||` in the page or in the function, and with a key that is set
  later. Existing graphs are rebuilt once.
