Fixed

- **Go: `x.(Closer)` no longer counts as a use of what x's own interface asks for.** With `x` a `Loader`, the line was listed as one that a change of
  `Loader.Load` breaks. Go asks that of a type, `x.(*File)`, and of an interface nothing. The same for each case of a type switch. Where both interfaces
  ask for a method of one name, the line is named as a possible one, since `go vet` refuses two shapes of it.
