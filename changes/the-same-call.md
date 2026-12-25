Fixed

- **A TypeScript function whose parameters only have other names is no change for who calls it.** `days(dateLeft, dateRight)` that becomes
  `days(laterDate, earlierDate)` told every caller "what this call gives for `dateLeft` goes to `laterDate` now". So did a name that stands in a
  type (`a is Row`, `keyof typeof row`), in a callback or in a tuple, and a type parameter more or less that this call does not meet (`<T>(x: T): T`
  to `<T, R = T>(x: T): R`, or to `<T, C>(x: T, options?: Opt<C>): T`). Two parameters that change places are still told, and so is a class that implements such an interface. A call that
  writes more or fewer type arguments than the function takes now is told as one that breaks. Other names say nothing in Go, Rust, Java and C
  either.
