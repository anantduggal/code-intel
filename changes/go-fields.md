Added

- **Go: the graph knows who reads and who sets a field, a constant and a package variable.** Each field of a struct with a name, each constant and each
  package variable is a symbol, and each place that reads or sets one is linked, with its line and with what is put in: `t.count = 4`, `Till{count: 4}`,
  `t.count++`, also through embedded types. `&t.count`, which others may set, counts as possible. Where systems declare one each, the file's own is meant.
