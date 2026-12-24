Fixed

- **`code-intel dead` says how it looked for uses in Go, Rust, C and C++.** The evidence of a dead function there read
  "name reads not collected for this language", as if nobody had looked. Each use is resolved to the definition that it
  means, which is the stronger proof, and the evidence says so now. A language plug-in from outside that traces calls and
  does not say that it finds the other uses gets no verdict any more.
