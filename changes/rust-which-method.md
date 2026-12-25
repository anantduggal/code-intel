Fixed

- **Rust: of several methods with one name, a call leads to the one that Rust runs.** It went to the first in the file: `Boxed::make()` to a trait's `make` beside
  the type's own, `b.mark()` to `mark(&mut self)` where a trait's `mark(&self)` runs, a `Cache<u16>` to the method of `impl Cache<u8>`, `bag.put(at, key)` to
  the first `impl Put<..>` whatever `key` is, and a call to a trait that is not in scope, as `waker.wake()` to a project's trait for `Waker`. Where the code does
  not say which one it is, each is a possible call.
