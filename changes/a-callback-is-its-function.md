Changed

- **A function in React's `useCallback` is a symbol, as the same function without it.** `const save = useCallback(() => …, [])` and
  `return { get: useCallback(async (url) => …, []) }` had none, so nobody could see who calls `save`, and a page that takes `get` out of a hook had
  no link to it. Your next build builds the graph once in full.
