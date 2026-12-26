Fixed

- **`diff-impact`, `pr` and `review` name the Go code that still uses a constant or a variable you take away.** Rename `Limit` in `money/money.go`, and
  `money.Limit` in another file compiles no more. For a function that was said; for a value the answer was only "code outside every function and
  class changed; what reads it is not followed". Now each line is named, with the systems that lose it where others keep it. In a review each name
  that a file has no more is told by itself, also one that it only passed on: until now the second one stood below the title of the first.
