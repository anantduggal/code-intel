Fixed

- **A bug that `code-intel review` with Codex finds in code that only moved is an issue again.** Where its line had the number of a line that your change deletes, it was taken for a question about the deleted line and stood in a note. Now a number is of
  the new file wherever that file has such a line; a line of the old file is told by its mark, `b12`, or by the function that the model names.
