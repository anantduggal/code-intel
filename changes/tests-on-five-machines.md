Changed

- **The tests of a pull request run on five machines at once.** One job divides the test files by the seconds that they took in an
  earlier run, and the check that a merge asks for is green only when every file ran in one part, once. Nothing changes in how
  code-intel behaves.
