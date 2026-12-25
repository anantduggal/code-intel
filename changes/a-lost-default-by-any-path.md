Fixed

- **A lost default export is told wherever it is imported.** Left out were files that take it through an index file which passes it on, under whatever
  name, files that import an index file as `'.'` or `'./index'`, and `import('./Card').then((m) => m.default)`,
  `const { default: Card } = await import('./Card')` and `require('./Card').default`. The files that import it are asked of the graph now. Where the
  default is a list or an object now, those who call or draw it are told, and those who only import it are not. `lazy(() => import('./Card'))` gets a
  warning: the file does not say that somebody reads the default.
