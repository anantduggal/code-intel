Added

- **A Go call that a changed signature breaks is told.** `Price(x int)` becomes `Price(x int64)` or gets another parameter, and a call that
  the change did not touch no longer compiles. The review said nothing where the function stayed in its file. It now names the calls
  that Go surely refuses, with the old signature and the new one: by the number of values and results, and by their types.
  `Price(1)` is none of them, for a constant takes the type that is asked for. A call that hands on a whole list, `Price(all...)`, is
  judged as well, and one that writes its type arguments, `Price[int](x)`. Two types are compared as Go does (Go spec, "Type identity"):
  a `Bag[int]`, declared as `type Bag[T any] []T`, fits `[]int`. Not told: what a type parameter stands for where the call does not
  write it, and whether a type has the methods that an interface asks for, but for one that is an interface itself.
  A field's tag that is written with escapes counts by its bytes, as in Go: a struct with `\xc3\xa9` in one was held for another type.
