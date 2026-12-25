Fixed

- **A test command that you copy runs what it says, and nothing else.** The other way to run a test, or that a command is the whole test script, stood
  behind a `#` on the same line. A plain zsh, which a Mac starts with, takes that for more arguments: `node --test a.test.mjs   # by itself: without the
  rest of the test script` ran a second test file. The command is alone on its line now, in the terminal, in the MCP answer and in the comment on a pull
  request, and the note stands below; `--json` has it in `notes`, and `tests-for --command` prints it to stderr. A name with a line break or another
  control character is written `$'a\012b'`, so nothing in a name can start a command of its own.
