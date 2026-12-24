Added

- **`code-intel review` reads the text of your open pull request by itself.** An issue that its author names and accepts is left out, as with
  `--description`. The text comes from the event of the GitHub run or through `gh`, wherever a review takes in the pull request's
  commits, as the plain command on its branch does; a review of open edits alone (`code-intel review HEAD`) does not ask. What is left out
  that way still counts for `--fail-on`. `--no-description` turns it off.
