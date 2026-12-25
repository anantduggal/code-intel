Fixed

- **`impact` and `callers` say of fewer lines that they hand a function on.** `x === price`, `isinstance(x, Cart)`, `except PriceError:`, `if (price)`,
  and `priceMock.mockReset()` were named as lines from which somebody can run it without naming it, so an agent opened them and the answer was not
  whole. They are uses now, no more; the function around each is among the users as before. `const { price } = shop` is one where the lines below only
  call `price`. Every line that proves nothing of the kind stays, and `price.bind(null, 1)` is new there.
