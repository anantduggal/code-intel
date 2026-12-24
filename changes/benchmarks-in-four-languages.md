Added

- `docs/benchmarks.md` shows Go, Rust and TypeScript projects beside the Python ones: how many of a project's calls have a link to the
  definition that the language's own compiler names, and how many links it contradicts or cannot judge (`eval/doc_numbers.py --calls`).
  Every number is measured anew, by judges that now ask at the place of the call and read calls inside Rust macros, and 1.000 stands only
  where no graded link is contradicted.
