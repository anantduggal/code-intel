Fixed
- **A `require` inside a function links the file it loads.** Only `const x = require('./m')` at the top of a file was read.
  Now every `require` and `import()` with a fixed path counts, also in backticks, and so do the names taken from it, as in
  `require('./m').a`. In Yarn's own repository, 208 more
  calls have a certain link, nearly all of them in its tests. Existing graphs are rebuilt once.
