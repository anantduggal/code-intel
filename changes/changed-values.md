Added

- **A changed constant names who reads it, in Python, TypeScript, JavaScript and Go.** You change a limit, a timeout or a table at
  the top of a file, and `diff-impact`, the MCP tool and the explorer now say where its value is read, in the
  files that your diff does not touch, too: `conf.py:BASE changed: read at conf.py:2, pay.py:6, pay.py:10 (through TIMEOUT)`.
  Before, they said "code outside every function and class changed; what reads it is not followed".
  - A constant that is made from the changed one is followed: with `TIMEOUT = BASE * 2`, who reads `TIMEOUT` is named too. (Not yet through `A, B = BASE * 2, 1` and
    `A += BASE`: the place itself is named.)
  - The comment on a pull request says how many values changed, at how many places they are used, and which are new since its last
    report. The tests that run who reads them stand among the tests to run.
  - In Go, a constant that repeats the one above it, or counts with `iota`, changes with it, though its own line did not.
  - A file gets a constant of its own over one that it gave on, or in Go one moves to another file and has another value now: it
    is named as `added` where a line that you did not touch reads it.
  - Other quotes, brackets or line breaks, and a comment on its line, are no change of a value (in Go and Rust another kind of text is one,
    `` `a` `` for `"a"`, and in C a comment behind a `#define`). Text in a JSX element is compared as it stands.
  - A constant of Rust and a `#define` of C are named with their change as well, and the old sentence stays beside them until the graph knows
    who reads them.
  - The old sentence also stays for a line that holds more than such a value: the body of a loop, `DEBUG = app.debug = False`.
  - In TypeScript and JavaScript the old sentence stays beside the answer: who takes the type of a constant (`typeof LIMIT`) has no link yet.
