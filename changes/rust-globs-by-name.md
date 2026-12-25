Fixed

- **Rust: a glob brings in what can be seen from where it stands.** With `mod m { pub use crate::a::*; pub use crate::b::*; }` a call `m::go()` led to a
  `fn go` of `a` that is private there, though Rust runs the `pub fn go` of `b`. The same for what `a` itself brings in by a private `use`.
  - A project with a module that brings in hundreds of others is built faster once more. Behind 200 lines like `pub use message::*;` a name was looked
    for in one file after the other until one had it. Now only those are asked that have it. A build of teloxide takes about 5 seconds of processor in
    place of about 9, and one of a thousand files that all give their names to one module 4 in place of 17.
