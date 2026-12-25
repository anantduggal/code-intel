Changed

- **A file with thousands of functions no longer slows down the search for unused code.** For each line that reads a name, all functions of the file
  were gone through to find the one around it. Now its lines and functions are gone through once, together.
