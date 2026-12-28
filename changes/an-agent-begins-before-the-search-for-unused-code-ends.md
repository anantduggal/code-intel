Changed

- **In a large project a review by Codex that you read in the terminal asks the model sooner.** Before, it first worked out which code of the whole
  project is not used, and only `--format json` and `--out` say that. Now it does so for these alone. A graph that is kept without it is finished
  when somebody asks for more, and need not be built again.
