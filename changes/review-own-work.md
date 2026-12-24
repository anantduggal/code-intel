Changed

- **`code-intel review` without a range reviews all that a pull request of your branch would hold**: its commits since it left
  the branch it goes to, and the staged, unstaged and new work. It used to see the uncommitted work alone, so after a commit
  there was nothing to review; `code-intel review HEAD` still does that. It finds the other branch in git (what `gh pr create`
  was told, the branch yours follows, the default branch of the remote), or you name it with `--base`; `prepush` finds it the
  same way. What is compared is said before a model is asked, and in the first line of the output.
