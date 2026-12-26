Changed

- **`code-intel review` with Codex reads a large pull request in parts, side by side.** With more than 50,000 characters in the changed files, up to six readers get files that belong together, whole, in
  place of one reader who has all of it. Where the diff is short enough, each has all of it and says first what the worst is that the change does to somebody who updates to it.
  What several of them say of one cause is one issue, and the worst harm leads. With the graph up to 3,000 changed lines are read, not 2,000: above that, what most other code depends on goes first, then new
  code, and data last. Each question names the files that it does not hold, so none is taken for missing. Of a data file the lines altered by hand are read, and a long table is named.
