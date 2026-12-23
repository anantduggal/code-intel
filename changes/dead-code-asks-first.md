Changed

- **Builds and updates look for dead code faster.** Every script, workflow and YAML file was taken apart to see whether it starts a Python
  program, also those that name none, and a whole Python file was parsed to look at one of its decorators.
