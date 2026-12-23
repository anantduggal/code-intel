Changed
- `code-intel build --incremental` starts fewer Git processes for small edits by combining file listings
  and reusing the commit history it reads to find files that change together.
