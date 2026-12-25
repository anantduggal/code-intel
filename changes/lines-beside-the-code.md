Changed

- **`impact` names a line of settings, a script or a page only where it may use the symbol, and counts the others.** For a function `set` it named each
  `set -e` of the shell, and for `test` each job `test:` of a workflow, so the answer was never whole. Now a line is counted, not named, where its form
  shows another meaning: the first word of a command, a key, a path, a part of another word, a comment, a sentence. The answer says how many there are and
  gives the command that lists them, for whoever renames or deletes the symbol: `code-intel sites --name set --beside`. Every other form is named:
  `lib:duty`, `on_pay: add_item`, `nox -s lint`, `gulp styles`, `<hook>add_item</hook>`. And every file that has a name is looked at: the answer stopped
  after 200 files, and could not be whole for a name that stands in more.
