Fixed

- **A request asks each address that it can have.** With `API.orders = "/api/v2/orders"` in one file and `fetch(API.orders)` in another nobody was
  found to ask for `/api/v2/orders`, and the address that `API` is declared with was told for certain; `let url = "/a"; if (beta) url = "/b"` before
  `fetch(url)` gave no address at all. Each value that is written is an address now, whichever file writes it, and of several none is certain.
  Existing graphs are rebuilt once.
