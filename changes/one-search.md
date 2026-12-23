Fixed

- **A review of a change with many functions starts sooner, and a large project no longer ends it.** `code-intel review` searched the
  whole project once for each changed Python function, to show the model who calls them. The searches for what still uses a removed
  name, for the uses of a changed field and for the documents that name a function tried each name on every line: with Apple's git, 80
  names in a project of 6,000 Python files took over two minutes, and then the review ended with an error. Now one search finds all
  names: there in 1.3 seconds with Apple's git and 0.22 with Homebrew's. With git's setting `submodule.recurse` on, a
  review of open edits showed the model no callers at all; now that setting changes no search.
