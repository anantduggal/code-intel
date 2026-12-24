# 0060. A language plug-in gives dead code its roots and the uses that are not calls

**Status:** Accepted (Rust plug-in, L4). Refines [0012](0012-dead-code-roots-before-dead-code.md).

## Context

[0012](0012-dead-code-roots-before-dead-code.md) kept Rust out of dead code until its roots were modelled and graded
against the bars of [0007](0007-dead-code-bars-and-the-deletion-oracle.md). Without roots, dead code called 1449 of
ripgrep's 3555 functions dead.

Dead code's roots are rules about Python: decorators, dunders, `__init__.py` exports, `pyproject.toml` entry points,
a package's public names. The Rust roots need facts that only the plug-in has:
- whether a crate is a library or a binary;
- which `mod` declarations are `pub`, and what each `pub use` re-exports;
- which impl block a method belongs to, and whether its trait is in the workspace.

Some Rust uses are also not calls, but they keep a function alive:
- a function passed as a value: `.map(Error::regex)`, `.or_else(default_fn)`;
- a function named in an attribute: `#[arg(value_parser = parse_millis)]`;
- a call written in a `macro_rules!` body. ripgrep's `messages()` is called only from its `message!` macro.

These uses are not CALLS edges. A CALLS edge says "called here", and the call graph is scored against
rust-analyzer, whose index has no reference at a macro definition.

With the roots alone, a first run still called 24 ripgrep functions dead, 6 in mini-redis and 7 in fd. rustc calls
none of them dead:
- 17 were passed as values;
- 3 were called from a macro body;
- 3 were named by clap attributes;
- 5 mini-redis methods were public API through a signature: `BlockingClient::subscribe` returns a
  `BlockingSubscriber`, which no path re-exports.

## Decision

Dead code reads two metadata keys, for every language:
- **`dead_code_root`**: a root, as a whole reason in dead code's own categories. The categories are
  `alive_entry`, `alive_protocol`, `alive_public_api`, `alive_exported` and `alive_reference`; module docs and
  `render` read those prefixes. The step uses `setdefault`, so dead code's own classifiers win.
- **`dead_code_refs`**: on the user, the node ids it uses without calling. Dead code counts the user as their
  caller, so a dead user keeps nothing alive.

After L3, the Rust plug-in sets roots that follow rustc's own reachability seeds:
- `fn main` at the root of a binary, example, build script, test or bench crate;
- every item of an `impl Trait for Type` block, and a trait's declaration of a method that an impl implements;
- a library crate's public API, at rustc's "reachable" level:
  - `pub`, and reachable from the crate root through `pub mod` or `pub use`;
  - or a `pub` type named in the signature or fields of an exposed item;
- `#[no_mangle]`, `#[export_name]` and declarations in `extern` blocks;
- functions an attribute names.

The plug-in records values and macro-body calls as `dead_code_refs`. It removes `dead_code_roots: false` from
functions and methods only. Types, consts and macros keep the flag, because a struct literal, a const read and a
macro use are not CALLS edges yet. Functions of a file outside every module tree keep it too, because `include!` or
a build script may compile that file. `#[cfg(test)]` on a single item now makes it test code, as it already did on
a module or an impl.

Rust dead code is graded by rustc itself (`eval/rustc_dead_code.py`):
- `--force-warn dead_code` overrides `#[allow(dead_code)]`;
- each target is checked in its own cargo invocation, libraries and binaries in test mode, because code-intel
  counts tests as callers;
- a flagged function rustc does not warn is a false positive, unless it is behind a cfg other than `cfg(test)`
  (unsure);
- planted dead code (0007) counts a plant only if rustc confirms it.

## Alternatives

- **A Rust arm inside `pipeline/dead_code.py`.** It would have to rebuild the crate and module tree the plug-in
  already resolved, and every new language would add another arm. With the hook, the next language plug-in sets
  the same two keys: Java's `main`, `@Override` and `Foo::bar` method references.
- **Value uses and macro-body calls as CALLS edges.** ripgrep has 113 such uses. They would count against call
  precision, which is measured against rust-analyzer, and they would make "calls" untrue.
- **Value uses as roots.** That is simpler, but a dead function's `.map(helper)` would then keep `helper` alive.
  The planted shape `value_use` checks this case; all 30 such plants are found.
- **Grade with one `cargo check --all-targets`.** Cargo prints an identical warning once, even when both the normal
  and the test build of a target raise it, so the test build looks silent. ripgrep's
  `TSeq::{new, sort, is_exact, max_literal_len}` are unused anywhere and are silenced by `#[allow(dead_code)]`.
  In the combined run they look used by tests. Checking `grep-regex` alone with `--profile test` shows them dead.
- **The deletion oracle of 0007** (delete, rebuild, run tests). For Rust, rustc's lint already gives the
  compiler's verdict for every item, in one check per target and without deleting anything.

## Evidence

Commands, for each of ripgrep 15.2.0 (e89fff8), mini-redis (3d93b42) and fd 10.2.0 (b191368):
```
python -m eval.rustc_dead_code collect --repo <repo> --out rustc.jsonl
code-intel build --repo <repo> --db <out>/graph.db
python -m eval.rustc_dead_code score --messages rustc.jsonl --graph <out>
python -m eval.rustc_dead_code plant --repo <repo> --dest <copy>     # then collect, build and score the copy
```

| Repository | Functions graded | rustc dead | Flagged dead | Precision | Recall |
|---|---|---|---|---|---|
| ripgrep | 3518 | 8 | 4 | 1.000 | 0.50 |
| mini-redis | 149 | 0 | 0 | none to judge | none to judge |
| fd | 415 | 0 | 0 | none to judge | none to judge |

- ripgrep's 4 flagged functions are the `TSeq` items above. The 4 it misses are helpers in a `#[cfg(test)]`
  module, which dead code's test rule keeps alive for every language.
- Planted, 56 functions of 8 shapes per repository:
  - private fn, orphan chain, dead cycle, `pub(crate)`, `#[allow(dead_code)]`, method, a value used only by a
    dead function, and `pub fn`;
  - found, of those rustc confirms: ripgrep 55 / 55, mini-redis 54 / 54, fd 56 / 56;
  - precision 1.000 on all three copies, with one unsure on ripgrep (a plant in a cfg-gated file);
  - each `pub fn` plant rustc keeps alive, in a module a library exposes, is kept alive by code-intel too.
- The bars of 0007: confirmed precision ≥ 0.95 and planted recall ≥ 0.90 are met. The possibly-dead tier is empty
  on the three repositories. History recall is not measured for Rust yet.
- Calls, definitions and IMPLEMENTS against rust-analyzer are unchanged: ripgrep calls 0.9996 / 0.9969 with the
  same 7111 edges.
- Cost on ripgrep: the calls phase median goes from 0.42 s to 0.46 s over 5 paired runs, and the roots pass takes
  0.015 s.
- Python graphs are unchanged: `python -m code_intel.graph_diff <main> <branch> --attrs` is IDENTICAL on click 8.1.7
  and on code-intel.
- Tests: `code_intel/tests/test_rust_plugin.py::test_rust_dead_code_roots`,
  `::test_rustc_oracle_scores_a_graph`, `::test_dead_code_keeps_rust_types_macros_and_orphans_out`.

## Consequences

- `code-intel dead` reports Rust functions and methods, each with a reason that names the root or the caller.
- Any plug-in can join dead code by setting the two keys, without an edit to dead code. It then says so of its files
  with `uses_are_resolved` (`pipeline/languages/base.py`, key `dead_code_uses` on the File node), and the evidence of
  each verdict names that proof. Symbols of a file that has neither this mark nor the names that it reads get no verdict.
- A language plug-in's roots are the ones the language itself makes (`main`, a trait impl, a library's public API).
  What a framework calls on the code's behalf (a route handler, a hook) belongs to the framework plug-ins of
  [0065](0065-framework-plugins.md); dead code reads both.
- Structs, enums, consts and macros are still not judged. They need reference edges for struct literals, const reads
  and macro uses first.
- Helpers in test code stay alive until dead code grades test code itself.
- A function used only through a path rustc resolves and code-intel does not (a proc macro's output, a build
  script's generated code) has no user in the graph. The planted and real runs find none on these three
  repositories, and rustc stays the check.

## Amendment (2026-12-17): C and C++

The C and C++ plug-ins set the same two keys (`pipeline/languages/cfamily_roots.py`, `cfamily_cpp_roots.py`;
[the C and C++ guide](../c-cpp.md#how-dead-code-is-decided) lists each root). Their roots are what a linker that
puts each function in its own section and removes the unused ones (`--gc-sections`) keeps: `main` and other entries
called by name, a library's API (export macros, installed or public headers, a shared object's functions), and names
at file scope; C++ adds virtual methods. Their uses that are not calls are values, names a macro body writes (pasted
ones too), and each `#if` twin a call may reach.

That linker is also the grader (`eval/linker_dead_code.py`), as rustc is for Rust: the pinned fixtures are compiled
with `-ffunction-sections` and linked with `--print-gc-sections`, a function is dead when every link holding it
removed it, and planted dead code counts only when the linker removes it too. C++ uses are by name, because a
receiver's type is often unknown: that keeps precision at the cost of recall where names repeat.

