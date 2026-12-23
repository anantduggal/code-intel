Fixed

- **Go 1.27: a method with type parameters of its own is read.** `func (s *Shelf) Find[K comparable, V any](key K, or V) V` was
  left out with everything the parser took for a part of it. The method, its calls and what it gives back have their links now,
  so `s.Find("a", Item{}).Sell()` leads to `Item.Sell`, as does `s.One[Item](x).Sell()`, where the type is written. A local function named `make` no longer spoils its file either.
