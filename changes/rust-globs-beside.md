Changed

- **Rust: a project with a module that brings in hundreds of others is built much faster.** One file of teloxide has 204 lines like `pub use message::*;`,
  and each name was looked for behind all of them, also after it was found. The search ends now where a name is found that every build has. A build of
  teloxide takes less than 10 seconds of processor in place of more than 50. What only some builds have, by a `cfg`, is still looked for behind each line.
