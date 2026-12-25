Fixed

- **A file that a package loads by its path is no longer called dead after an edit in another file.** One file says `migrator("migrations/*.ts")`,
  another one has the function, `migrator(dir)`, that gives the path to a package: `new Umzug({ migrations: { glob: dir } })`. When an edit made
  that function begin to give it on, `code-intel build --incremental` did not look at who calls it, and the migrations stood there as dead until
  the next whole build. A function that gives it on through a third file is followed as well.
  - Your next build builds the graph once in full.
