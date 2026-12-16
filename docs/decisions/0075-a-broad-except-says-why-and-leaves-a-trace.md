# 0075. A broad except says why and leaves a trace

**Status:** Accepted (c80f571, 0277108, f5078eb: ruff rules BLE001, S110, S112 and G in `[tool.ruff.lint] select`,
and the shrink-only list in `[tool.ruff.lint.per-file-ignores]` of `pyproject.toml`). Extends
[0011](0011-quality-gates-that-ratchet.md).

## Context

The logging style was already consistent. On `8d34098`:
- every library package logs through `logging.getLogger`: 34 files in `code_intel/`, 22 in `pipeline/` and 9 in
  `search/` (`grep -rlE 'logging\.getLogger\(' <pkg> --include='*.py' | grep -v /tests/ | wc -l`);
- `pipeline/` and `search/` have no `print(`;
- `ruff check --select G,LOG` found 2 findings.

Errors were the gap. `ruff check --select BLE001` found 44 `except Exception:` handlers that neither re-raise nor log at
error level with the traceback. Most are deliberate fallbacks: an optional store that fails to start, a lookup that may
miss, one item of a batch. But nothing told a reader which handlers were meant that way, and several lost the reason
for the failure:
- `logger.warning("Failed to retrieve Notion page %s", page_id)` named the page but not the error;
- `except Exception: return None` and `except Exception: continue` logged nothing at all (`--select S110,S112` found 3).

When one of those paths fails in a user's run, the log says something went wrong but not what.

## Decision

A broad `except Exception` is allowed only as a deliberate boundary, and it must say so and leave a trace:
- **It re-raises, or** logs at error level with the traceback (`logger.exception(...)`). Such a handler passes BLE001 as
  it stands.
- **Or it is marked** `# noqa: BLE001 - <what failure is tolerated, and what happens instead>`, and it still logs:
  - the exception's message in the log line (`logger.warning("... %s", exc)`) when the degraded path is expected and
    the user should know;
  - `exc_info=True` at debug level when the failure is routine (a lookup that may miss), so the traceback is there
    when someone turns on debug logging.
- **Never silently** `pass` or `continue` (S110, S112).
- **`logger.exception(...)`**, not `logger.error(..., exc_info=True)` (G201). Also no f-strings in log calls (G004):
  the arguments are formatted only when the record is emitted.

The lint gate enforces this with ruff's BLE001, S110, S112 and G rules, as a ratchet like the formatter's in 0011.
Thirteen files that other open branches are changing keep their current handlers through
`[tool.ruff.lint.per-file-ignores]`, which lists each file with only the codes it still violates. The list only
shrinks: a file leaves it in the fix-up that follows its branch's merge.

## Alternatives

- **Narrow each handler to the exceptions it expects** (`except (OSError, ValueError)`). This is the better end state
  for many of them, but it changes behaviour, because an unexpected error would now propagate. That belongs in
  module-by-module changes with tests, not in a lint sweep.
- **BLE001 without the noqa convention.** It accepts only error-level logging. Deliberate fallbacks would then log at
  error level, which is noise for an optional store that is simply not configured.
- **tryceratops (TRY).** It is more opinionated about try/except structure than the problem needs.
- **Leave it.** New broad handlers would keep arriving without a reason or a trace.

## Evidence

- Census on `8d34098`, `ruff check --select <rules> --exit-zero .` (ruff 0.14.14):

  | Rules | Findings |
  |---|---|
  | BLE001 | 44 in 18 files |
  | S110/S112 | 3 |
  | G | 2 |
  | LOG | 0 |

- This change fixes 18 findings in 10 files that no open branch is changing. The other 31 are in the 12 files listed
  first. Code merged up to `2cbdfbb` added one more, an S112 in `eval/dead/deletion.py`, a module whose owner has
  open changes beside it, so the list holds 13 files with 32 findings on `2cbdfbb`
  (`ruff check --isolated --target-version py311 --select BLE001,S110,S112,G <the listed files>`).
- No behaviour change beyond log output. Every handler keeps its type and its fallback, and only log calls and comments
  change. `python -m code_intel.graph_diff BEFORE AFTER --attrs` is IDENTICAL on click `934813e`, rich `43d3b04` and
  code-intel itself, and the full suite passes.

## Consequences

- A new `except Exception` fails `ruff check` (CI and `test_lint.py`) until it re-raises, logs with the traceback, or
  carries `# noqa: BLE001 - <reason>`. The reason is what a reviewer reads.
- The debug-level traces stay silent by default; turn on debug logging to see them.
- `[tool.ruff.lint.per-file-ignores]` holds the ratchet's remaining files. Shrinking it to zero, and narrowing the
  handlers where the expected failures are known, are follow-ups.
