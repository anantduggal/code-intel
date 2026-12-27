Fixed

- **A Python file in an old encoding no longer ends the build of the whole project.** Where a file declares latin-1, Shift JIS or another encoding and has a letter such as `ü` in a name,
  the build could end with an IndexError, or names and places in that file were wrong. Builds, updates and reviews now read it as Python does. When a change removes a function with such a
  letter in its name, a review can still miss a use of it in a file with an old encoding.
