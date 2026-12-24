Changed

- **An answer about a Go field, constant, variable or type knows where in the line the name stands.** `t.count + t.count` are two uses, and a word beside it that only
  looks the same is no longer left for you to check. A place where a value gets into a field without its name, `Till{4}` or `Till(other)`, says that.
