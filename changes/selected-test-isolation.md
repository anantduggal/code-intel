Security

- **`code-intel review --run-tests` has changed.** It now uses offline Docker workers with a trusted local
  `--test-image`. When tests cannot run, the review explains why and continues. For a change you trust,
  `--run-tests-here` runs pytest on this machine in a separate copy with a clean environment. This local option
  can access your files, network and credentials. Use `--test-python` and `--test-env` only with this option.
