Fixed

- **A new function that only has the name of a deleted one is not told as still using its methods.** A file with `createWSContext(ws)` was deleted and
  another package got a function of that name; its `socket.close()`, on a socket of the browser, was told as a call of the removed `close`.
