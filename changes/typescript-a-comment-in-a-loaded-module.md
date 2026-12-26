Fixed

- **An update follows a module that is loaded behind a comment.** `export const load = () => import(/* webpackChunkName: "till" */ "./shop")` in one
  file, `(await load()).open()` in another: when `open` was taken out of `shop.ts` and came back, or was new there, an update of the graph did not link
  the call again; a whole build did. The same held for `require` and for a comment on a line of its own.
