Fixed

- **A search for many names is quick on a Mac with Apple's git, too.** `diff-impact` and `review` ask git where the names of a change stand. Apple's git does
  not compile that pattern: it tried each name at each word of the project. With 1,150 names one search took 100 seconds, and one that takes 120 ends the
  command with an error. What the names begin with is written once now, so git is done with most of them at the first letter.
