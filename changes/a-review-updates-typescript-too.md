Changed

- **A review of a TypeScript or JavaScript change builds the project's graph once, not twice.** The graph of the changed side is
  made from the other side's by the files that changed and those that import them, as for Python and as `code-intel build
  --incremental` does. A change of a project file that decides links, such as `tsconfig.json`, still builds it whole.
  - The first review after this version builds its graphs anew.
  - Your next build builds the graph once in full.
