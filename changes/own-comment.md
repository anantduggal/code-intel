Fixed

- `code-intel pr --post`, and so the GitHub Action, edited the first comment on a pull request that holds its hidden
  marker, whoever wrote it. Somebody who had pasted the marker into a comment got the report written into that comment. It
  now edits only a comment that its own account wrote, and writes a new one when there is none.
