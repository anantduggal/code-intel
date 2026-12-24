Added

- **`explain`: "how does X work" in one answer.** Ask your agent to explain a feature in your own words ("messages and bells", "task boards")
  and it gets the code that the topic runs through, from the command or route where it begins down the calls, the constants, and what your
  README and docs say of it, in one call. Before, it asked for one function after the other or read the files. A word that no function has is
  shown where it does stand; of a settings file, a `.env` or a file whose changes you hide from git only the place, never the text, which can
  be a key. In the terminal: `code-intel explain task boards`. Run `code-intel setup` once more for the rule that tells your agent to start
  there.
  - `context` with a lot of code stays an answer, too. Claude Code put one of more than 50,000 characters into a file, and Codex cut the
    middle out of one of more than 10,000 tokens. For Codex `code-intel setup` now writes a higher limit for both tools (from Codex 0.152 on);
    until you run it again, they give Codex an answer that fits.
