Fixed

- **`diff-impact` and the pull request comment say who breaks also where a script, a test or a page uses, at the top of its file, a function,
  class or type that you deleted.** `price(1)` outside of every function, `export const three = price(3)`, and an import of `price` that
  nothing else in the file goes with are told under "will break" with their line, and `--fail-on will-break-outside` fails for them. Before,
  `diff-impact` had such a file under "removed, but still referenced" alone, and that check passed. Python, Go, and TypeScript and JavaScript
  with `import`.
