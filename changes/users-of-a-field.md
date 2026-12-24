Fixed

- **`callers`, `impact` and `context` know the fields of a type.** `code-intel callers Cart.total` said "No symbol named `Cart.total`"; now it
  lists who sets the field, to what, and who reads it, each with its lines. `cart.py:Cart.total` finds it too, a bare `total` where nothing
  else has the name, and a field that the type has from a base or, in Go, from a struct that it embeds.
