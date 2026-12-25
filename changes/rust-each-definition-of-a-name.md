Fixed

- **Rust: a name that one module defines twice under two `cfg`s leads to both.** With `type Stack = A` under one `cfg` and `type Stack = B` under
  the other, a call on a `Stack` led to `A` alone, and to nothing where the second was a struct beside an enum: in tokio `Driver.park` had no
  link to `IoStack.park`, and `JoinSet.poll_join_next` led to the `poll` of a build without the runtime. A call under a `cfg` leads to the one
  that is built with it.
