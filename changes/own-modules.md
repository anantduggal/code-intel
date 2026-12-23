Security

- **The GitHub Action and the review load only installed Python modules.** Python also looked in the folder of the
  checked-out repository, so code of a pull request could be loaded in place of one of its own modules. Update the Action
  if your workflow runs on `pull_request_target`, or on `pull_request` with a token that may write or on your own runners.
  On `pull_request` with GitHub's defaults, a fork's code had a token that may only read. In `code-intel review` it
  concerned `--backend codex --graph-tools` and `CODE_INTEL_REVIEW_AT_ONCE=1`.
