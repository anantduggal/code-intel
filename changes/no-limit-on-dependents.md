Changed

- **An edit of a file that more than 500 others import is an update, too.** `code-intel build --incremental` built everything again then. For
  TypeScript it reads the files again that import the changed one, and the rest of the graph stays.
