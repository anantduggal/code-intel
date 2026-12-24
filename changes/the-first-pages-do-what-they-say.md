Fixed

- **The README and the quickstart do what they say for a new user.** They begin with `uv tool install --python 3.13 ...`, which brings
  its own Python: a new Mac has no `pip`, Homebrew's Python refuses `pip install`, and Python 3.14 is not accepted. The line that
  added the server to Claude Code by hand registered it for the wrong folder; `code-intel setup --repo click` does it right for all
  three agents. A command can be pasted into a Mac's terminal: what stood behind it as a comment is in the text now. Both pages show
  a real answer and say which calls it does not hold.
