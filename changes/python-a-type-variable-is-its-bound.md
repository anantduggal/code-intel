Fixed

- **Python: a parameter or a result written as a type variable has the type that it is bound to.** With `T = TypeVar("T", bound=Cart)`, `cart.total()` of `def pay(cart: T)` and `load().total()` of
  `def load(kind: str) -> T` had no link, so `callers` and `impact` of `Cart.total` left them out. Where an argument or the class says
  what `T` is (`def find(kind: type[T]) -> T`, `class Bag(dict[str, T])`), nothing is claimed of the bound.
