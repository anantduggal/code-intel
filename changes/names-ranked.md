Fixed

- **`impact`, `callers` and `where` could miss the symbol you meant when more than 50 share its name.** They read the first 50
  matches that the database returned and chose among those. So a test could be offered while the function itself was not in the
  list, and a name could be taken as clear although a second function has it. Now all matches are ranked, and the counts are
  true: `where` said `50+`. The same goes for `where` with a part of a name, which stopped at 100, and for the server when a graph
  has no search index. In `where --json` the key `capped` is gone, as nothing is cut before `total` is counted.
