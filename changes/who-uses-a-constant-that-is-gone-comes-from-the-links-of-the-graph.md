Fixed

- **A review by Codex with the code graph gets the places that used a constant which the change takes away, also in TypeScript, JavaScript and Rust and beside others of its name.** The graph of before the change has a link from nearly each of them, and the review looked for such uses in Python and Go alone.
  The agent got the lines that have the name in their place, and where two or more other things have it only where those are. The answer says "still use" only where the names in the code show it: elsewhere
  an object, a declaration file, a crate or a macro can give the name now.
