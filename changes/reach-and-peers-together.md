Fixed

- **`code-intel review --reach --peers` prints the review again.** Asked for both, it ended with `KeyError: 'peers'` in place of the review
  as soon as the change called a function of the project, after the model had answered. Only `--format json` worked. The facts about the called
  functions stand once, at the start of the code around the change.
