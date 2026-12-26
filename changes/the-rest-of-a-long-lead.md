Fixed

- **A review can look up the places of a name that the change deletes.** Where a deleted function or constant is still used in more than 150 lines, the
  model is told the first 150 and where to ask for the rest. It asked, and got the first 60 lines that have the word in them, for no graph has a link to
  what is gone. Now it gets the places that the review itself had found, as many as one answer holds and the others counted by file, then the other lines
  that have the name, and where something else of that name is still there.
