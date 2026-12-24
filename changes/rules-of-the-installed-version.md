Changed

- **After an upgrade your agent goes by the rules of the new code-intel; `code-intel setup` need not run again.** The rules and the procedures were copied
  into `CLAUDE.md`, `AGENTS.md` and the skill files on the day of `setup`, and stayed as they were. Now the server says them itself, and that they hold over
  such a copy. The files keep a few lines that point there; `code-intel rules` and `code-intel skill NAME` print the texts of the installed version. A build
  or setup that you run brings older files to this form and names each one. Where these files are in git, upgrade together: an older code-intel lacks the
  two commands.
