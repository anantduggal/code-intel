Security

- **A change that you hide from git stays on your machine.** You can edit a file and tell git not to see the edit
  (`git update-index --skip-worktree` or `--assume-unchanged`), as people do with a password in a settings file. A
  `code-intel review` of uncommitted changes still read the file from the disk: a line of it that uses what you changed, or a
  function or test that calls it, was sent to Codex or Claude and could stand in the report. That was so since a review
  can ask a model (16 December 2026). Now a review reads what git holds of such a file. `--docs-root` with a folder of your
  project also read files that git ignores; now it leaves them out. If a password stood in such a file and you have reviewed
  uncommitted changes with a model, or used `--docs-root`, change the password.
