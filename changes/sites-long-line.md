Fixed

- **`callers` and `sites` answer at once in a project that holds a bundle.** A minified library or a data table is one line of up to 2 MB. For each
  place of the name on it the line was read again: in a project with a copy of `html2canvas.min.js`, one line of 196,623 characters, a question for
  a short name took seconds, and before this release `sites` did not come back. Now a line is read once. The answers are the same as before.
