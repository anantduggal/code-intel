Changed

- **`callers`, `impact` and `sites` open only the files that hold the name.** They read every file of the project for each question. A build notes now which
  file holds which word, in the graph's database, and an update renews that for the files that changed. What is said is still read from your files as they
  are now, and a file that is new or was edited since the build is read in any case. A graph of an older version is built anew once.
