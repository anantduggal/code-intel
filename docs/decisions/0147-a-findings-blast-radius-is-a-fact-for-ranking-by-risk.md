# 0147. A finding's blast radius is a fact for ranking by risk

**Status:** Proposed (`code_intel/review/blast.py`, the `review-blast` command in `code_intel/review/cli.py`).

## Context

A review's findings should be ordered by true risk: what breaks, how likely it is, and how wide. Today they are
ordered by severity and the model's own confidence. "How wide" is something code-intel knows from the graph: who calls
the changed code, through which entry points outside code comes in, and which data it writes that other code reads.
`checks.changed_symbols` has a per-symbol summary, but only direct callers, only per symbol, and with no entry points
or data paths. A ranking needs it per finding, and an offline test needs it for findings that were stored before
this existed.

## Decision

- `blast(report, path, line, side="") -> Blast` measures the innermost changed symbol that holds the finding's line.
  For a base line (`side="LEFT"`, code the change deleted) it uses the base graph. It gives:
  - `callers`, `caller_files` and `outside_diff`: non-test callers within two calls;
  - `entry_points` and up to 5 `entry_names`: the symbol and those callers that outside code comes in through by
    design;
  - `tests`: the tests that reach the symbol;
  - `data_paths` and up to 5 `data_names`: names the symbol's own changed lines write that other non-test code reads;
  - `depth_cut`: the walk stopped at `MAX_CALLERS` (200).
- A place in no changed symbol gets an empty `Blast()`, never a guess.
- An entry point is a route handler, or a symbol whose dead-code root is a deliberate way in: exported (`__all__`), a
  declared entry point, or a framework registration (route, task, signal, plugin, registry, injected dependency).
  "Public API of a library" is left out: in a package every public name has it, so it cannot tell findings apart.
- `blast_all(report, issues)` measures a list and searches the change's data sites once. It records `blast_s` in the
  report's stats.
- `code-intel review-blast [RANGE] --findings FILE` prints a stored output with `blast` added to every finding (any
  top-level list of findings that name a path, or a bare list), from the change's graphs and with no model. The file
  is not changed, and nothing else in what is printed differs from it.
- This module holds facts only. The ranking that weighs them belongs to the review's issues and stays behind its own
  flag; with the flag off, an issue's JSON is unchanged.

## Alternatives

- **Extend `changed_symbols`.** It summarises symbols for the review context, and its numbers are already shown to
  models. Changing its depth or meaning would change every prompt. A separate per-finding measure changes nothing until
  a ranking asks for it.
- **Count every public name as an entry point.** In a package that is nearly every caller, so the count would only
  repeat `callers`.
- **Walk callers to any depth.** On a large tree that is slow, and beyond two calls almost everything reaches
  everything. Two calls with a cap is enough to tell a leaf from a hub.

## Evidence

`test_review_blast.py`, on a planted stock app whose change edits a function that two entry points reach through one
caller:
- the finding gets 3 callers (not the one three calls away), and 2 entry points: the export and the route, not the
  public functions;
- it gets the test that reaches the function, and the field another module reads;
- a deleted function's base line gets its callers in the base graph;
- a place outside every changed function, or with no line, gets an empty radius;
- the cap stops the walk and says so;
- a batch gives each finding what it alone would get, with one data-site search;
- `review-blast` prints a stored output with the radius added to each finding and nothing else changed;
- a line stored as digits is that line, and any other non-number is no place.

## Consequences

- A ranking by risk can read how wide a finding reaches without asking a model, in a review run or offline on
  stored outputs (`review-blast` prints them with `blast` added; the file itself is not changed).
- A stored line written as digits ("12") is read as that line; any other value that is not a number gets an empty
  radius, as a place in no changed symbol does.
- `blast_all` costs one data-site search per change plus a capped walk per finding; `blast_s` records it.
- Until a ranking flag reads it, nothing in a review's output changes.
