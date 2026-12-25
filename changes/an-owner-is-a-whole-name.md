Fixed

- `code-intel review --graph-tools` took `WishCart.total` for `Cart.total`, because the one name ends with the other. When
  only `WishCart` had such a method, the model got its code and callers as the answer.
