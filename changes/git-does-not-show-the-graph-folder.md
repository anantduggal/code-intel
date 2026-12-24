Fixed

- **git no longer shows `.code-intel/` as a new folder of your repository.** After a build it stood in `git status`, and
  `git add -A` took the graph along. Now the folder has a `.gitignore` of its own, as `.venv` has. One that you put there stays
  as it is, and a folder that you name with `--db` gets none, unless it is called `.code-intel`. A folder from before gets it
  with the next build that has something to do.
