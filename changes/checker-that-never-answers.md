Changed

- **Python: a type checker that dies in a project every time no longer makes each update a full build.** `code-intel build --incremental` asks it
  once, alone. When it answers, its links are back. When not, the update reads the edited files alone. Only with `CODE_INTEL_CHECKER=1`.
