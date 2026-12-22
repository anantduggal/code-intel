Fixed

- `code-intel build --incremental` with other languages than the last build (`--no-language`, `[languages]`) builds
  everything again. An update parses changed files only, so the unchanged files of a language that was switched back on
  stayed out of the graph, and those of one that was switched off stayed in it. A graph built before this version is built
  anew once.
