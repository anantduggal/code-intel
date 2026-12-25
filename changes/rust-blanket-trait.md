Added

- **Rust: a method that a type has only through `impl<T: Named> Tag for T` has its callers.** `orange.tag()` had no link, so `callers tag` said that
  nobody calls it. Now it leads to that impl where the trait is in scope and the type meets the bounds, by the project's own impls and derives;
  where nobody here can say that (a type of another crate as a `Future`), the call is a possible one.
