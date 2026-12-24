Fixed

- **A half-written line takes no function out of the answers any more, in any language.** An open brace, bracket or string above a
  function in TypeScript, JavaScript, Go, Rust, Java and others put the functions below it out of the graph until the line was finished.
  Now such a file stays as it was when it could be read last, and the answer names the line. An error that takes nothing away holds
  nothing up. `code-intel build --incremental` does the same; `code-intel build` reads what is on the disk.
