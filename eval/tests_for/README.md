# tests_for benchmark: selected tests against per-test coverage

Does `code-intel tests-for SYMBOL` select the tests that really run the code? Are the ones it lists first right?
How long does a call take? The bars were written down before the measurement and were not moved after it.

## Setup

- **Repositories:** pallets/click @874ca2b and Textualize/rich @43d3b04. Each has a graph built at that commit.
- **Truth T(f):** the pytest node ids (parametrization stripped) whose run executes a body line of the function,
  with nested definitions left out. It comes from the repository's own suite run with per-test coverage contexts.
- **Functions:** every function and method under `src/` (click) or `rich/` (rich) that at least one test runs:
  365 and 733.
- **Development and held-out sets:** click was the development set, and the method was tuned on it. Rich was
  held out and measured once, with the final version.

```bash
cd click && pytest --cov=click --cov-context=test --cov-report= tests        # writes .coverage
python eval/tests_for/coverage_truth.py click/.code-intel/graph.db click click/.coverage src/ tests_for_click.json
```

Rich's pytest writes the context ids relative to `tests/` (`test_align.py::...`). The script maps each one onto
the repository path the graph uses by a unique path suffix. The run had 10 rendering failures in
`test_syntax.py`, from a newer Pygments than the pinned one. Coverage still records the lines a failing test ran.

## Bars (pre-registered) and results

| # | Metric | Bar | click | rich |
|---|--------|-----|-------|------|
| T1 | Executing tests selected (micro recall) | ≥ 0.80 | 0.865 | 0.822 |
| T2 | Selected tests that execute it (micro precision) | ≥ 0.40 | 0.276, a miss | 0.154, a miss |
| T3 | Precision with direct paths only (no INSTANCE hop); recall | ≥ 0.60 | 0.492 / 0.404, a miss | 0.474 / 0.268, a miss |
| T4 | First 10 listed that execute it, mean over functions | ≥ 0.70 | 0.392, a miss | 0.398, a miss |
| T5 | Functions with every executing test selected | ≥ 0.50 | 0.447, a miss | 0.574 |
| T6 | Latency per call, p50 / p95 (normal priority, 1-min load ~18) | ≤ 500 ms / ≤ 2 s | 108 / 148 ms | 91 / 317 ms |
| T7 | Answers within 1,500 tokens | 100% | 100% (max 1,143) | 100% (max 1,165) |

On the same truth:

| | click recall / precision | rich recall / precision |
|---|---|---|
| Reverse CALLS search, 4 hops (what `review` and `pr` list) | 0.058 / 0.683 | 0.124 / 0.618 |
| First version (graph and fixtures, no INSTANCE or MENTION hops) | 0.373 / 0.508 | |
| Share of the suite selected | 0.56 | 0.30 |

- **Recall passes, precision does not.** Static reach selects every test that holds an object of a class whose
  method runs the code. It cannot tell which of them make that method run (`Context.fail` runs only on a usage
  error).
- **On click, every cut by depth trades recall against precision along one curve.**
  - Direct paths up to 2 hops: recall 0.09, precision 0.88.
  - Everything: recall 0.87, precision 0.27.

  No cut meets both bars.
- **Where the first 10 work:** 0.58 for the click functions that have a direct test path. For the two thirds
  that have none, it is 0.24.
- **Two graph stores, one answer.** `select_tests` gives the same selection through the database and through
  the in-memory graph `review` builds. To check it on a repository, run `view_check.py`, with the function ids of
  a `DUMP` file:

  ```
  DUMP=hits.jsonl python eval/tests_for/coverage_truth.py ...   # as above
  python eval/tests_for/view_check.py click hits.jsonl scratch/ view_check.json
  ```

  On click: 365 of 365 identical. MemoryView indexes the graph in 1.2 ms, and a call takes 33 ms at p50 against
  103 ms through Kuzu.
- **Not measured yet.** The coverage benchmark has not run on JavaScript, TypeScript, Go or Rust projects.
  `tests-for` selects JavaScript and TypeScript tests by file. Unit tests check Go and Rust on a built repository.
