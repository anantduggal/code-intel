Fixed

- **A link that leads out of the project no longer ends a review.** Where git holds a symbolic link to an absolute path, or
  past the top of the project, `code-intel review main...HEAD` with Codex (the default) or `--backend claude-agent` ended with
  "the model review failed" before any model was asked. The model now gets the project without such links. Files in Git LFS
  are given as git stores them, their pointers: they were fetched before, and the review failed where that was not possible.
