# 0036. tests_for over-approximates, then ranks by hop distance

**Status:** Accepted (`code-intel tests-for`, `code_intel/advanced/tests_for.py`).

## Context

"Which tests exercise this code?" sets what a developer runs before pushing, and what CI runs for a change. A
missed test is a regression that ships. An extra test costs only time. So the selection must find nearly every
test that runs the code, and then say which ones to run first.

The graph's call edges alone do not get there.

- `review` and `pr` list tests through a reverse CALLS search, 4 hops deep. On click that finds 6% of the tests
  that run a function, and on rich 12%.
- In click, 97% of the tests a first version missed had no forward path in the graph at all. A test writes
  `@click.command()` on a nested function, then calls `cli.make_context(...)` or `runner.invoke(cli)`. The
  decorator builds the `Command` through a variable (`cls = Command`), so no edge leads from the test to the
  methods that run.

## Decision

- Search backwards from the code through calls, inheritance, implementations, imports and type uses, 6 hops
  deep, as `trace` does.
- Add four hops the graph has no edge for:
  - **INSTANCE: from a method to its class.** Whatever builds or receives an object of the class may run the
    method. These hits are marked "may".
  - **MENTION: from a class to the code that names it.** This covers factory defaults, registries and string
    annotations. It is read from the source of the files that import the class.
  - **Fixtures, and calls on a fixture's object.** pytest injects a fixture by parameter name, and the graph
    cannot see that.
  - **Test names.** A last guess.
- A path takes at most one INSTANCE hop. Private methods get none.
- Rank:
  - paths without an INSTANCE hop first;
  - then fewer hops;
  - then tests whose file is named after the code's module or class;
  - then path confidence.
- For a diff, look from every changed symbol, however many there are. Among tests equally far, each changed symbol has its
  best test before any has two, and the first command holds every test at most one hop away.
- Give two commands: the closest 25, then all of them.
- Recognise each runner's tests: pytest `test*`, Go `TestXxx` in `_test.go`, Rust functions with a test attribute
  (with their cargo target), and JS/TS test files.

## Alternatives

- **The reverse CALLS search that `review` and `pr` use.** Its precision is high (0.68 / 0.62), but its recall is
  0.06 on click and 0.12 on rich. Most tests that run the code never show up.
- **INSTANCE hops without a limit.** "Holds an object that holds an object of the class" selects nearly every
  test. In the unit-test shop, a `ping` test is reached from `Cart.total` because the client it builds has a
  second method that takes a cart.
- **Name reads only, for MENTION.** These are the parsed reads the build stores for Python files. On click,
  recall falls from 0.865 to 0.775 at nearly the same precision (0.291 against 0.276), because string
  annotations (`ctx: "Context"`) are not reads. Name reads remain the fallback when no source is on disk.
- **Test files named after the module, or test files that import it, as selections.** On click they were right
  for 41 of 1,096 and 2 of 864 selections. They were dropped. The file name stays only as a ranking tie-breaker.
- **The file name before the hops.** For one symbol the two orders are close: precision of the first 10 is 0.451 with the
  name first and 0.439 with the hops first on click, 0.540 and 0.533 on flask, 0.444 and 0.444 on rich. For a diff the
  name says nothing: with 69 changed symbols nearly every test file is named after one of them, and a test that calls the
  changed code directly stood at place 1,341 of 1,759. It stands at place 84 of 1,773 with the hops first.
- **A depth cut-off instead of ranking.** Every cut traded recall for precision along one curve:
  - direct paths up to 2 hops: recall 0.09, precision 0.88;
  - everything: recall 0.87, precision 0.27.

  No cut met both bars. So nothing is cut, and the list is ranked.
- **Per-test coverage data.** It is exact for the code it covers. But it needs a coverage run, goes stale with
  every change, and most repositories do not keep it. This is the next step, and it adds to the graph search
  rather than replacing it.

## Evidence

Measured against per-test coverage (`pytest --cov-context=test`). The truth is the tests whose run executes a
line of the function. Commands and data are in `eval/tests_for/README.md`; the bars were written before the
measurement.

| | Bar | click (development set, 365 functions) | rich (held out, 733 functions) |
|---|---|---|---|
| Recall | ≥ 0.80 | 0.865 | 0.822 |
| Precision | ≥ 0.40 | 0.276 (miss) | 0.154 (miss) |
| Precision of direct paths only | ≥ 0.60 | 0.492 (miss) | 0.474 (miss) |
| First 10 listed that run it | ≥ 0.70 | 0.391 (miss) | 0.398 (miss) |
| Functions with every executing test selected | ≥ 0.50 | 0.447 (miss) | 0.574 |
| Share of the suite selected | | 0.56 | 0.30 |
| Latency per call, p50 / p95 | ≤ 500 ms / ≤ 2 s | 106 / 141 ms | 88 / 312 ms |
| Largest answer (all within 1,500 tokens) | | 1,133 tokens | 1,165 tokens |
| Recall of the CALLS-only 4-hop search | | 0.058 | 0.124 |

- **First version, on click:** recall 0.373, precision 0.508.
- **Rich was measured once, with the final version.**
- **Go and Rust** are covered by a unit test on a built repository (`test_advanced_tests_for.py`). It checks the
  test functions, the hop ranking and the `go test -run` / `cargo test --test` commands. Neither has been
  measured against coverage on a public repository yet.

## Consequences

- The "all" command is the safe set, and it runs 30-56% of a suite. It finds 82-87% of the tests that run the
  code: 7-14 times what a plain call search finds. What it still misses runs through dynamic dispatch that no
  name in the source points to.
- Precision is low, so a "may" hit is a lead and not a claim. Every line says how the test reaches the code.
- `review` and `pr` can call `select_tests` instead of their CALLS-only search, and would gain the same recall.
- Measured coverage, when a repository keeps it, would make the answer exact for the code it covers. It is the
  next step.
