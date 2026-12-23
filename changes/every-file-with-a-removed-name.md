Fixed

- **`diff-impact` reads every file that names something removed.** It parsed the first 200 files that have the name as a word,
  in a comment too, and called each use in the rest unclear from its text. A removed method with a common name (`of`, `get`)
  was so said to be used at calls of other classes, also where the class stands right beside the call. The limit is gone; a
  file where the name of a method stands in prose alone is not parsed.
