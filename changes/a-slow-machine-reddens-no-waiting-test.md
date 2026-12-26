Fixed

- **A review test no longer fails by chance on a slow machine.** The test of a review that waits for a program at work gave that program a fixed
  time between its steps. It says one step at each look at the test's clock now. Nothing changes in how code-intel behaves.
