Fixed

- **A review no longer says that a call fails because another function has the same name.** Where a file sets a name itself (`load, names =
  hooks()`), a call of it was held against the only function of that name in the project, and reported as an error. Findings that
  say "this line fails" now need a link that the code makes.
