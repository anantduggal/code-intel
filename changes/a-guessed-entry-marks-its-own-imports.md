Fixed
- **A link is "possible" only where its own import is a guess.** Where one file imported a package of the repository by a
  compiled entry whose source nothing names, all links into that package from outside became possible ones, also those by
  the path of the file, which are certain. Which links were marked could also depend on the order of the files. In a file
  that imports the package both ways, they stay possible. Existing graphs are rebuilt once.
