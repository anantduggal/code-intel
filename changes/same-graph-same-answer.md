Fixed

- **The same code could give two different answers.** Where two results are equally good, the one that the database
  returned first was taken. That order differs between a full build and an update of the same code, and `impact` could even
  differ between two runs on one graph. A fixed rule decides now.
  - `code-intel impact` and `code-intel callers` name the plainest reason for a dependent: a call before a type use. Where a
    symbol uses several methods of a class equally surely, `callers` always names the same one.
  - The three callers and callees that the hook adds to a search are the same ones each time.
  - `diff_impact` with `include=["all"]` or `["summary"]` lists the surest and nearest symbols first, as `impact` does.
  - The lists of communities, processes, coupled files, changed symbols and endpoints, the kinds in `overview` and the
    dead code in the explorer keep one order.
