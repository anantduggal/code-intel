Changed

- **`impact` of a name with very many symbols answers at once.** The answer is the list of these symbols, for all of them have no room in one. Before that was
  known, the files were searched for the lines that no link explains, for one symbol after the other, and what was found was thrown away: 1.5 seconds
  for a name of 15 methods in a Go project.
