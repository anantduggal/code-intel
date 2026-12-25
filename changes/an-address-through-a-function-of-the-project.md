Fixed

- **An address that is written later is found through the project's own function, too.** With `get(API.orders)`, where `get` sends the request, and
  `API.orders = "/api/v2/orders"` in some file, nobody was found to ask for `/api/v2/orders`, and `let url = "/a"; if (beta) url = "/b"` before
  `get(url)` gave no request at all. Each value counts now, as it does for `fetch(API.orders)`. Existing graphs are rebuilt once.
