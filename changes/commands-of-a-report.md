Fixed

- **The tests to run come with a command that can run them, in Go, Rust, JavaScript and TypeScript, too.** The comment on a pull request,
  `diff-impact` and `prepush` said `python -m pytest pay/pay_test.go`, whatever the language. They say `go test ./pay -run '^(TestPrice)$'` now,
  `cargo test --test pay -- prices`, or the project's own test script with the file, as `tests-for` does. Python is as before.
  - Tests in a language that has no runner here are named as files, without a command.
  - `--json` has the commands under `test_commands`, beside `tests`.
  - In all of these and in `tests-for`: a Go module in a folder is entered first (`(cd server && go test ./pay)`), and a Rust file that several
    tests share (`tests/common/mod.rs`) is no test target of its own.
  - A test in the folder of a route (`app/[slug]/page.test.js`) is run, too. jest, playwright and `node --test` read a name as a pattern, so
    `node --test` found nothing there and was green; where a script starts it, the command is the whole script now.
  - A test that imports `@playwright/test` gets `npx playwright test`, where the project's test script starts jest, vitest or another test
    program: it never ran there.
  - A Go test that is a method of a suite (testify) is run with its package: `-run` finds functions only, and was green without it.
  - A test file that the diff edits runs whole, and is listed in Go, JavaScript and TypeScript wherever it lies (`pay/pay_test.go`). What a test
    only reads (`tests/data/orders.json`) is not in `tests` any more.
  - In a terminal a command is one line, however narrow the window is.
