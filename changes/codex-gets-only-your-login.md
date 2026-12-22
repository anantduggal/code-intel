Security

- **The codex check of a review ran with the user's own Codex setup.** With the codex CLI installed, it checks what Claude
  found in a `code-intel review`. The call read your Codex config file and started the MCP servers named there. Your
  personal `AGENTS.md` and the names of your skills stood in its prompt, and the whole text of a skill when a changed line
  had its name behind a dollar sign. It could also run commands that read any file and your environment. Now it has no
  shell. Of your Codex setup it has the login, the `.env` file beside it and the model provider you chose, nothing else. It
  needs codex 0.147 or newer. With an older one, or when codex keeps your login in the system's keychain, Claude checks, and
  the review says what to do.
