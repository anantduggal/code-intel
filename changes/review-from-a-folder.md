Fixed

- **`code-intel review` works in every folder of a repository.** Typed below the top folder, it stopped with "is not a git
  repository". It now reviews the whole change, as it does at the top; `review-context` and `review-blast` do so too. Where a folder
  is in no repository, or git does not open it, the error has git's own reason.
