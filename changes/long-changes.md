Fixed

- **A long change is read whole.** The model that reviews got the first 60,000 characters of the diff, and the one that checks its
  issues 30,000. The rest was left out without a word: behind a changed lock file, that could be your own edit. The model now gets as
  much as it can hold, and a longer change is read in parts, four at a time. Only lock files,
  files marked as generated and the end of a single line longer than a part can stay unread, and the notes name them. When the model gives no
  answer for a part, the review names the files that nobody read, says `incomplete` and ends with 2: it never passes as
  "No issues found".
