Fixed

- **Python: a call on a value that is sent into a generator is linked.** In a function that returns `Generator[Request, Response, None]`,
  `response = yield request` gives a `Response`; `response.read()` had no link.
