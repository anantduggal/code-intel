Fixed

- **Go: `diff-impact` and `code-intel pr` say who breaks when a function or a type goes.** `diff-impact` told each line that has the word as "unclear", also one with a
  name of its own. Now a line that uses it is among the places that break, in its package and in others, in tests, and under another name of the import; where only some
  builds lose it, the line says which: `main.go:5 on windows`. A line that goes on working, as through an alias, is not told, and one that may read another copy of the
  package, as another module of the repository that asks for a published version, is unclear. `--fail-on removed-referenced` counts these lines of Go as well.
