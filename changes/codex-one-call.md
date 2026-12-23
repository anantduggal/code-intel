Changed

- **`code-intel review --backend codex` asks one model once.** It asked codex twice and then had Claude check the answers, so it
  needed both logins to be whole. `--draws 2` and `--checker auto` bring that back, and the review says that no second model
  checked it. A review by Claude, and one with `--units`, are as before.
