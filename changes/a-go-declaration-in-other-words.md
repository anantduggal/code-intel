Fixed

- **A Go declaration that says the same in other words is no change for who calls the function.** `func Add(x interface{})` that becomes
  `func Add(x any)`, `[]byte` for `[]uint8`, `os.FileMode` for `fs.FileMode`, another name for a parameter, results that lose their
  names: `diff-impact` and `pr` listed every caller under "may not fit" for that. The types are read now, each as its own side of the diff
  declares the names in it, in a parameter, a result, a bound, a field and an alias. Parameters that change places among the same types are
  told in words, because the compiler takes the old call: "`from` and `to` have changed places, both are `string`: the compiler does not see it".
