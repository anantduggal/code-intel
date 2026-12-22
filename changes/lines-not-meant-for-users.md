Fixed

- A review prints only what is meant for you. Each one printed two lines, "Files that git does not hold in ... are not
  known", about the folders in which it reads the two commits. Its findings were not touched. A build with `--frontend` no
  longer reports two feature-flag files as missing in a project that has none.
