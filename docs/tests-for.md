# Tests for a symbol (tests_for)

`code-intel tests-for SYMBOL` answers "which tests exercise this?". It lists the tests closest to the code
first, by hop distance in the graph, and prints the command that runs them. It works for a function, method,
class or file, and with `--diff RANGE` for everything a change touches. It reads Python, Go, Rust and JS/TS.

| Command | The tests for |
|---|---|
| `code-intel tests-for Context.invoke` | a symbol; with `--json` for scripts |
| `code-intel tests-for --diff main...HEAD` | a pull request: the code it changes |
| `code-intel tests-for --diff HEAD --command` | the uncommitted changes; prints only the commands, for CI |

## Turn it on in the MCP server

`tests_for` is an opt-in tool, like [`trace`](trace.md), [`span`](span.md) and [`why`](why.md). You can turn it on
by name, with the group `advanced`, or with `all`:

```console
$ CODE_INTEL_TOOLS=core,tests_for code-intel serve --db .code-intel/graph.db
```

Or set it in `.code-intel.toml` at the repository root:

```toml
[mcp]
tools = ["tests_for"]    # or ["advanced"]
```

The MCP tool takes `target`, `diff`, `max_tests` and `token_budget`, and gives the same answer as the CLI.

## The answer

```
# tests_for: augment_usage_errors
266 tests in 18 files: 190 reach it; 76 hold an object of a class that does (181 ms).

Run the closest 25 first:
  pytest tests/test_arguments.py::test_nargs_star tests/test_arguments.py::test_nargs_tup ...
Then all 266:
  pytest tests/test_arguments.py tests/test_basic.py ...

Closest first (hops from the code; "may" = through an object of a class whose method reaches it):
1. tests/test_arguments.py::test_nargs_star  [6 hops, calls runner.invoke]
...
```

- **Two commands.** The closest 25 give fast feedback. "All" is the safe set to run before merging. For a diff, the first
  command holds every test at most one hop from a change, also when they are more than 25.
- **What to know of a command** stands on a line below it: that it is the whole test script, or how the other test program is started where no
  script says which one it is. A command is alone on its line, so you can copy it. `--json` has these lines in `notes`, by the command, and
  `--command` prints them to stderr.
- **Each line** gives the hops from the code and how the test reaches it: a direct call, a pytest fixture, a
  method called on a fixture's object, an object of a class whose method reaches the code ("may"), or a name
  match.

## How it finds them

A reverse search from the code, through the edges that make code depend on code: calls, inheritance,
implementations, imports and type uses. It goes 6 hops deep. It adds four things the graph has no edge for:

1. **Fixtures.** A pytest fixture that reaches the code selects the tests that take it as a parameter, within
   its conftest's folder. If the fixture builds an object (`runner` builds a `CliRunner`), a call on that
   parameter in the test (`runner.invoke(...)`) reaches the method it names.
2. **Objects (INSTANCE).** A method runs on an object of its class. So whatever builds or receives one (a
   constructor call, a parameter typed with the class, a subclass) may run it. These hits are marked "may" and
   rank after the direct ones. A path takes at most one such hop. Private methods (`_name`) are left out, since
   their own class calls them through `self`, which the graph already resolves.
3. **Names of classes (MENTION).** Code that names a class may build one: a factory default (`cls = Command`), a
   registry, a string annotation (`ctx: "Context"`). It is read from the source of the files that import the
   class. Without the source, it comes from the name reads the build stores for Python files.
4. **Test names.** A test named after the code (`test_parse_args` for `parse_args`) is a guess. It is listed
   last.

A Python test is a `test*` function or method in test code. A Go test is `TestXxx` in a `_test.go` file. A
Rust test is a function with a test attribute (`#[test]`, `#[tokio::test]`, `#[rstest]`, ...), and the command
names its cargo target (`--test checkout` for `tests/checkout.rs`). For JS/TS the unit is the test file, since
`it` / `test` callbacks have no names in the graph.

## Measured

Two public repositories, scored against per-test coverage (`--cov-context=test`). The truth is the tests whose
run executes a line of the function: 365 functions on pallets/click @874ca2b, 733 on Textualize/rich @43d3b04.
Click was the development set. Rich was held out and measured once, with the final version. The bars were
written before the measurement.

| | Bar | click | rich |
|---|---|---|---|
| Executing tests found (recall) | ≥ 0.80 | 0.865 | 0.822 |
| Selected tests that execute it (precision) | ≥ 0.40 | 0.276 (miss) | 0.154 (miss) |
| Direct paths only: precision / recall | ≥ 0.60 | 0.49 / 0.40 (miss) | 0.47 / 0.27 (miss) |
| First 10 listed that execute it | ≥ 0.70 | 0.39 (miss) | 0.40 (miss) |
| Functions with every executing test selected | ≥ 0.50 | 0.45 (miss) | 0.57 |
| Share of the suite selected | | 56% | 30% |
| Latency per call, p50 / p95 | ≤ 500 ms / ≤ 2 s | 108 / 148 ms | 91 / 317 ms |
| Largest answer (budget 1,500 tokens) | 100% within | 1,143 tokens | 1,165 tokens |
| For comparison: reverse calls only, 4 hops (what `review` and `pr` list) | | recall 0.06 | recall 0.12 |

- **What it is good for:** the safe set. It finds 82-87% of the tests that run a function, against 6-12% for a
  plain reverse call search. It does that while selecting 30-56% of the suite.
- **What it is not:** a short exact list. Static reach cannot tell which of the tests that hold a `Context` make
  it call `fail()`, so precision is low. Two thirds of click's functions have no direct test path at all, and
  for them the first 10 are right a quarter of the time.

The commands, bars and data are in `eval/tests_for/README.md`. The design, and what was tried against it:
[decision 0036](decisions/0036-tests-for-over-approximates-and-ranks.md).

## From Python

`code-intel review` and `code-intel pr` can ask the same question in-process. `select_tests` reads the graph
through a view: the stored graph, or the graph `review` builds in memory for each side of a change.

```python
from code_intel.advanced.graphview import MemoryView, StoreView
from code_intel.advanced.tests_for import select_tests

hits = select_tests(StoreView(store), targets, roots={"": repo_root})          # a built database
hits = select_tests(MemoryView(snapshot.graph), targets, read_text=read_file)  # an in-memory graph
```

- `targets` are `NodeInfo` rows, from the view's `infos(ids)`.
- `read_text(path)` returns a file's text by its graph path, or None. Use it when the files are not in a folder
  on disk, for example when they are read from git. Without `roots` or `read_text`, Python files fall back to
  the name reads stored at build time, and calls on fixture objects are skipped.
- A `MemoryView` indexes the graph once, in about a millisecond on click, and never changes it. Build one per
  graph and reuse it.
- Each hit has stable fields: `depth` (hops; 0 when the target is the test; None for a name guess), `may` (the
  path goes through an object of a class), `reason` and `node_id` (the runner's id). Direct hits are those with
  `depth is not None and not may`. Hits are sorted by `rank()`, and every "may" hit comes after every other hit.
  A name guess in a test file named after the module can rank above a deeper direct hit, so filter on those two
  fields rather than taking the first N.

Both views give the same selection, hit for hit. This is checked on every read of a test graph, and on click's
review graph for all 365 measured functions. Through the in-memory view a call takes 33 ms at p50.

## Not yet

- The coverage benchmark has run only on Python projects. JavaScript, TypeScript, Go and Rust have not yet been
  measured against coverage on a public repository. Unit tests check Go and Rust on a built repository.
- Coverage data, when a repository has it, would give an exact answer for the code it covers. tests_for does not
  read it yet.
