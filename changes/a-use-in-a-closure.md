Fixed

- **Rust: what a block in a function declares counts there, and there alone.** A `use` in a closure that is handed on,
  `thread::spawn(|| { use crate::far::go; go() })`, was not read, so the call led to another `go` or to none. Of two functions, types or macros of one
  name, in two blocks of a function or in a block and in the module, each call led to the last one, and `dead` named the other, which is in use.
