Fixed

- **A review by Codex that you read in the terminal ends when the model is through.** Since the JSON has what code-intel's own checks find, every such
  review ran them beside the model and waited for them to their end, though the text shows nothing of them. They run for `--format json` and `--out` alone now.
