Fixed

- **A project with a class in a function that looks for its own kind builds again.** `function make() { class Own { constructor(it) { while (it instanceof
  Own) { it = it.inner } this.inner = it } } ... }` in a TypeScript or JavaScript file ended the build in a `RecursionError` and left no graph. TypeScript's own
  compiler is written so, so every project that keeps a copy of `typescript.js` was hit, such as Deno.
