Fixed

- **No command on the docs pages and in CONTRIBUTING.md has a comment behind it, so a Mac's terminal takes it as it is written.**
  The zsh of a Mac takes `#` for a comment in a script only: typed or pasted, it hands the words behind it to the command. 70
  lines on 16 pages had one, behind a command or on a line of its own. Most of the commands then stop with "unexpected extra
  arguments"; others go wrong in another way. What the comments said is in the text now, or in a table. `docs/local-embeddings.md`
  named a command that does not exist, `code-intel update`; it is `code-intel build --incremental`.
