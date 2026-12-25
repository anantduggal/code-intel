Fixed

- **The first TypeScript of a project is in the graph before you commit it.** In a project without any, a new `price.ts`, `price.js`, `Price.vue` or program of
  Node.js was left out of every answer, and `build --incremental` said that nothing had changed, until the file was committed or something else was edited.
