Changed

- **A review with Codex starts at once, also in a large project.** The whole project was written into a temporary folder before
  the model was asked, and removed afterwards, though a review opens a few dozen places. The tools that Codex reads with now
  take each file, each search and the list of files from git itself. They also see files that `export-ignore` keeps out of a
  `git archive`, such as tests: those were missing.
