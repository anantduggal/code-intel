Fixed

- **`code-intel build` of several repositories no longer ends with an `AttributeError` when one with Go code comes before another.** With two entries
  in `[[repos]]`, the first with an interface in Go, the build stopped in the second one, `'NoneType' object has no attribute 'metadata'`, and there
  was no graph; a folder with a README was enough for the second. It was so since 24 December 2026 (#722). The reader of Go still knew the
  interfaces of the first repository. Each repository has readers of its own now.
