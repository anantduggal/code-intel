Fixed

- **`callers` and `impact` of a Go package variable name who sets it.** Asked about `Default`, both left out a function that only does
  `lib.Default = 8`; now it is there with its line, and the command `callers` shows to what each sets it. Until now only the page of the
  variable in the explorer had them.
