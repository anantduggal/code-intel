# 0003. Every call edge carries its resolution tier and a confidence; no guessing by name

**Status:** Accepted. Tiers since the first tracer; name-only matching retired as a source of edges.

## Context

Impact, callers and dead code all stand on `CALLS` edges. A static tracer for a dynamic language must choose between
leaving a call out and guessing its target, and both errors cost something:
- a **wrong edge** invents a caller, which inflates impact and keeps dead code alive;
- a **missing edge** hides a caller, which shrinks impact and can make live code look dead.

The original tracer fell back to matching the bare name anywhere in the repo. On the base commit, those name-only
edges were 18.3% of click's `CALLS`, 2.4% of rich's and 8.4% of code-intel's.

## Decision

- Each edge records `resolution_tier` and `confidence`:
  - `same_file` 1.0;
  - `import_resolved` 1.0, including `mod.func()` through an imported module (`571da0f`);
  - `receiver_method` 0.8: `self`/`cls`, or a receiver whose type is declared or constructed.
- A call the tracer cannot place is **left out**:
  - a recursive call never falls through to a name match (`8b436ca`);
  - nor does a bare call to a definition the parser skipped (`e8498cf`).
  - The `global_fuzzy` tier (0.5) still exists in the code, but it produces no edges on the public fixtures.
- The tools show the tier: `callers` marks low-confidence calls, and impact ranks by confidence.
- Dead code does not trust the missing edges blindly. A symbol whose name is *read* somewhere (a dispatch dict, a
  `getattr` string, `__all__`) is only "suspected" (`5f2fb7c`; see [0007](0007-dead-code-bars-and-the-deletion-oracle.md)).

## Alternatives

- **Keep name matching for recall:** Jedi graded those edges, and the wrong ones were concentrated there. A
  confident-looking wrong caller misleads an agent more than a missing one, which the agent can still grep for.
- **Run a type checker during the build (pyright, Jedi):** more recall, but it is slow, works for Python only, and
  the build would then depend on it. These tools are the *graders* instead (`eval/jedi_calls.py`,
  `eval/oracle`), and a grader must stay independent of what it grades.
- **One confidence for every edge:** simpler, but consumers could then not tell a proven edge from a heuristic one.

## Evidence

- Name-only share of `CALLS`, click / rich / code-intel: 18.3% / 2.4% / 8.4% at the base, 0 / 0 / 0 at `ceff8e3`.
- CALLS precision over every edge, graded by Jedi (`python eval/jedi_calls.py`), click / rich: 0.993 / 0.987 at
  the base, 1.000 / 1.000 at `ceff8e3`. [Benchmarks](../benchmarks.md) has today's value.
- The cost is recall. On the PyCG micro-benchmark the tracer finds 0.406 of the call edges, at precision 0.887
  (`eb38e40`). Precise resolvers reach about 0.94. Closing that gap without giving back precision is open work.

## Consequences

- Precision numbers are trustworthy, while recall is the known gap. Impact and dead code inherit it, so both say how
  their answer was reached.
- New resolution rules add a tier with its own confidence, and are graded against Jedi before they land.
