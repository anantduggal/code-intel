Changed

- Agent reviews focus on code and settings when a change also includes tests, documentation, lockfiles or generated files.
  The review names the files it skipped by kind. Tests and docs no longer count for the limit of 2,000 changed lines, so more of the code of a large change is read.
  Markdown prompts and instructions with Agent Skills front matter or nearby program code stay in scope.
