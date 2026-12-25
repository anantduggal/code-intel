Fixed

- **A review reads every file of the commit.** Folders that a project keeps out of its releases (`export-ignore` in `.gitattributes`: often
  `tests/`, `scripts/`, `docs/`) were missing on both sides of a review: a caller there was not named, and what only they use could be
  called dead. A review names them now, and the folder that `--backend claude-agent` reads has them, too.
