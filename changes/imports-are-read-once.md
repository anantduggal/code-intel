Fixed

- **Python: a build looks up what a file imports, it no longer goes through all its imports for each name in a call.** The same for the fixtures of
  each test. The answers are the same.
