# 0012. A language joins dead code when its roots are modelled, not when its calls are traced

**Status:** Accepted (Rust plug-in, L3). Refines [0006](0006-calls-traced-below-l3.md).

## Context

[0006](0006-calls-traced-below-l3.md) keeps a language out of dead code until its calls are traced: "when a plug-in
reaches L3, it drops the flag, and its symbols enter dead code automatically. That step has to be graded."

Rust shows that traced calls are not enough. Dead code reads "no caller" as "unreachable". In Rust, many live
functions have no caller in the graph, and that is correct for the graph:
- **trait impl methods.** A call through a generic or `dyn` receiver resolves to the trait's declaration, as
  rust-analyzer resolves it, not to each impl. `fmt`, `drop`, `from`, `next` and `deref` are called by std or by
  operators, never by name.
- **entry points:** `main` of every binary, `build.rs` and examples.
- **the public API of a library crate**, which other crates call.
- **`#[no_mangle]` / `extern "C"` functions**, and functions passed as values (`.map(Self::parse)`).

Rust's plug-in never set `calls_traced: false`, so its symbols were in dead code from L1 on:
- **main at L2** (no Rust calls): 131 of mini-redis's 149 functions and methods were reported dead.
- **this batch at L3** (calls traced, recall 0.9996 against rust-analyzer on ripgrep), still with no Rust roots:
  - ripgrep 15.2.0: 1449 of 3555 dead. Of these, 940 are trait impl methods, 181 `pub` library functions and 5
    `main`s.
  - mini-redis: 39 of 149 dead.
  - fd 10.2.0: 124 of 421 dead.

## Decision

A plug-in whose calls are traced, but whose entry points dead code does not model yet, marks each symbol
`metadata["dead_code_roots"] = False`. Dead code leaves those symbols out, exactly as it does for
`calls_traced: False`: they get no `dead_status` and are reported alive.

Nothing else reads the flag. The symbols keep their CALLS edges, communities and the generated call maps.
`callers`, `impact` and `trace` work as usual. The plug-in drops the flag once its roots are modelled and graded
against the dead-code bars of [0007](0007-dead-code-bars-and-the-deletion-oracle.md). For Rust that is L4.

## Alternatives

- **Set `calls_traced: false` on Rust at L3.** That keeps dead code quiet, but the flag would then be untrue. The
  generated module pages would say that Rust calls are not traced and drop their call maps, and Rust would leave
  community detection. Those consumers trust the edges, and at L3 they are right to.
- **Add Rust roots in this batch.** The roots need their own model and their own grading:
  - impl → trait-declaration links;
  - external traits treated as callers;
  - crate-level public API;
  - fn-pointer references.

  Shipping them ungraded would replace one false report with another of unknown size.
- **Leave it as it was.** A Rust repo's dead-code report would be mostly wrong: 9 in 10 functions on mini-redis
  on main.

## Evidence

- Every count above is the status of each Rust Function/Method node, from two commands:
  ```
  code-intel build --repo <repo> --db <out>/graph.db
  python -m eval.dead_code_by_language <out> --language rust
  ```
  - 131 of 149 (mini-redis 3d93b42): main at `e27a79c`.
  - 1449 of 3555 (ripgrep 15.2.0), 39 of 149 (mini-redis) and 124 of 421 (fd 10.2.0): the parent of this
    record's commit, which has L3 calls but no flag.
  - After the change, the same command prints `rust: 0 of N dead (skipped N)` on all three.
- With the flag, no Rust symbol is reported dead on the three repos. Python graphs are unchanged:
  `python -m code_intel.graph_diff <main> <branch> --attrs` is IDENTICAL on click 8.1.7 and on code-intel.
- `code_intel/tests/test_rust_plugin.py::test_dead_code_skips_rust_until_its_roots_are_modelled`.

## Consequences

- Dead code is silent about Rust until L4, which is a gap but not a wrong answer. `callers` on a Rust function
  with no callers still says so, and the reader can judge.
- Every plug-in decides two things separately: when its calls are traced (0006) and when its roots are modelled
  (this record). A new consumer that reads "no caller" as "unused" must honour both flags.
- L4 for Rust must report against the 0007 bars before the flag goes.
