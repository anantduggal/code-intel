Fixed

- **`callers` and `impact` name a call through a field again.** After `self.price = price` the line `self.price(2)` runs the function `price`, and it
  stood under "Not it", for the field has the same name. It is listed for you to read now, once code hands the function on by its own name: as a
  value, `Till(price)` or `Till { price }` in Rust, as what it gives for that, `price.s(3)`, or to a decorator of the project. To call it, to compare
  it with `==` or `is`, or a line that is only `price.cache_clear()`, hands nothing on. In TypeScript a member that an interface, a type or a class
  declares with the type of a function, without code of its own, counts as such a field: after `return { price }` for a `Box`, or
  `return { ...fees }` with the whole module, `b.price(2)` is listed. In Python and Go a method counts as handed on also where the type of `x` in
  `keep(x.price)` is not known.
