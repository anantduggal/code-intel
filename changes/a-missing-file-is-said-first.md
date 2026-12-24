Fixed

- **A file that is not there is named at once.** `code-intel review --description FILE`, `review --verify FILE` and
  `prepush --description FILE` first did all their work and then ended with a Python traceback when the file did not exist or was a
  folder. They say so now before they start, with exit code 2.
