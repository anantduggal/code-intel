Changed

- **Rust: a project with a module that brings in hundreds of others is built faster once more.** Behind 200 lines like `pub use message::*;` a name was
  looked for in one file after the other until one had it. Now only those are asked that have it. A build of teloxide takes about 5 seconds of
  processor in place of about 9, and one of a thousand files that all give their names to one module 4 in place of 17.
