Fixed

- **A TypeScript or JavaScript file that begins with a blank line no longer ends the build.** With one letter that is not ASCII behind it,
  `const é = 1`, a call in such a file stopped the build of the whole project with "list index out of range", or was shown at a wrong column.
  Without such a letter, the text of a method in an interface, and of a field that holds a function, was cut too late by as many letters, and an
  `import()` of a path that is put together did not count as one that takes every export.
  Existing graphs are rebuilt once.
