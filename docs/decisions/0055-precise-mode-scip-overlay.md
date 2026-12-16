# 0055. Precise mode lays a SCIP index over the plug-ins' calls, site by site, and never replaces them

**Status:** Accepted (Python). Refines [0003](0003-resolution-tiers-and-confidence.md): a fifth tier, `scip`.

## Context

The tree-sitter tracer leaves out a call it cannot place ([0003](0003-resolution-tiers-and-confidence.md)). That keeps
precision high, but recall is the known gap: on the PyCG micro-benchmark (696 cases, 1,503 edges) the tracer finds
0.406 of the call edges, at precision 0.887. Most of the missing edges need types the source does not spell out: an
unannotated parameter (`def checkout(cart): cart.total()`), a method inherited through the MRO, an attribute's class.

Compiler-grade indexers (scip-python, scip-java, scip-typescript, rust-analyzer) resolve exactly those, and write the
result as a SCIP index. eval/ already decodes SCIP for the oracles. The question was how a build should use one.

## Decision

- `code-intel build --scip INDEX` (repeatable) reads an index made beforehand. The build never runs an indexer. Without
  the flag, the build is unchanged.
- **An overlay, site by site.** For each call site of the index (caller, line) whose caller and callee are graph
  symbols:
  - a plug-in edge to the same callee is **confirmed**: tier `scip`, confidence 1.0, old tier kept in
    `tree_sitter_tier`;
  - a missing edge is **added** with tier `scip`;
  - a plug-in edge from that site to another symbol *of the same name*, inferred from a receiver's type, is
    **replaced**;
  - but in a Python file, where the plug-in bound that name through the file's own imports and definitions
    (`same_file`, `import_resolved`), its edge is **kept** and the index's is not added. A name bound twice (one of two
    conditional imports, an import shadowed by a later `def`) is called through its last binding, which the plug-in
    follows and scip-python does not. Java names are not rebound and scip-java is javac, so there the index replaces
    any rival, an overload the plug-in chose included.
  - Everything the index does not resolve keeps the plug-in's edges.
- **Callers come from the smallest range around the call**, the index's definitions and the graph's spans both
  counting, from the `def` line so that a decorator belongs to the scope it runs in. The graph's one node per name
  spans its last definition (a property's setter, not its getter). scip-python records only the first of several
  `@overload` definitions. Either source alone misattributes. Definitions map to graph nodes by qualified name, so a
  property's getter, setter and deleter all reach its one node. A name right after `def` or
  `class` is never a call, even where the indexer records a redefinition as a reference.
- **Coverage is reported on every run**: the graph files of the index's languages that have a document in it, with
  examples of those that do not. When no path matches, the message says the index was probably built away from the
  repository root.
- It runs through a generic hook, `pipeline.build.POST_CALLS`, set only for that one build, after the calls phase and
  before communities, processes and dead code, so all of them read the precise edges.
- **A document whose file changed since indexing is skipped whole**: every definition it records must still name its
  symbol on its line, or its stale positions could attach calls to the wrong callers. The build names the files.
- `--scip` with `--incremental` is refused, since an index is a snapshot. A later incremental build keeps the precise
  edges of unchanged files and re-traces changed ones with their plug-in.
- The SCIP decoder moves from eval/scip_oracle.py to `code_intel/scip/decode.py`, since eval/ is not in the wheel;
  eval/scip_oracle.py re-exports it. Its one change is a return type on `_fields`, added for the type ratchet.
- **Graders:** the PyCG micro-benchmark and the human labels in eval/labels. Never pyright or Jedi: scip-python is
  built on pyright, and a grader must stay independent of what it grades.

## Alternatives

- **The index instead of the plug-ins' calls:** the index alone misses edges the plug-in links. Of the receiver edges
  humans labelled correct, scip-python found 9 of rich's 13 and 9 of click's 10, where the plug-in found 12 and 10. An
  index from an incomplete environment silently loses far more: click without `src/` on the path gave 484 call edges,
  against 1,720 with it.
- **Union of both edge sets:** keeps the plug-in's wrong edge at a site the index resolved otherwise, and adds the
  index's wrong answer where the file's own binding was right.
- **The index wins every disagreement:** the first version did this. On PyCG micro it removed 2 correct plug-in edges
  (both names bound twice) for 1 wrong one (a receiver), and on the labelled repositories no disagreement arose. The
  rule now follows which side resolved the name the way Python does.
- **Run the indexer inside the build:** it would add Node.js or a JVM, an installed environment and 7 to 17 s per
  Python repository to every build, for one language at a time. The build stays fast and dependency-free, and precise
  mode is opt-in.
- **A per-language precise resolver (PyCG-style value flow):** a separate track. A SCIP index records what names
  resolve to, not where values go (`h = f; h()`), and 436 of the 787 PyCG micro edges that even the union of both misses
  are of that kind.

## Evidence

scip-python 0.6.8, scored by `eval/precise_mode.py` through `apply_scip_overlay` on the tree-sitter graph. Each
grader indexes every case or repository itself:

```bash
npm install -g @sourcegraph/scip-python                       # MIT
# PyCG micro-benchmark: vitsalis/PyCG at 855432172f91 (Apache-2.0)
git clone https://github.com/vitsalis/PyCG /tmp/PyCG && git -C /tmp/PyCG checkout 855432172f91
uv run python eval/precise_mode.py pycg --bench /tmp/PyCG/evaluation/micro-benchmark/snippets --out pycg.json
# human labels: the labelled repositories at the labels' commits (eval/labels/README.md)
git clone -q --depth 1 --branch 8.1.8 https://github.com/pallets/click /tmp/src/click
git clone -q --depth 1 --branch v13.9.4 https://github.com/Textualize/rich /tmp/src/rich
git worktree add /tmp/src/code-intel d5d1d2c
uv run python eval/precise_mode.py labels --src /tmp/src --out labels.json
```

- PyCG micro, CALLS precision / recall:
  - tree-sitter 0.887 / 0.406;
  - scip-python alone 0.875 / 0.462;
  - union 0.872 / 0.476 (its extra recall is edges into nested functions, which are not graph nodes);
  - **overlay 0.877 / 0.463**.
  True positives go from 610 to 696 (mro 23, classes 21, type hints 10). No correct tree-sitter edge is lost. One wrong
  receiver edge is replaced, and the kept rule is right on its 2 sites.
- Human labels (click, rich, code-intel):
  - symbols labelled alive by an in-repo call that have a caller: 55 → 65 of 69 (scip-python alone 64);
  - correct receiver edges: 34 of 35 kept (scip-python alone 29);
  - labelled-wrong edges: 0.
  0 tree-sitter edges are lost, and 357 / 383 / 124 are added.
- The graders caught three attribution bugs before this record: `@x.setter`, `def` lines recorded as references, and
  getters or `@overload` stubs outside the graph's span. Each now has a test.
- Cost: reading the index takes 0.11 to 0.27 s per repository, and click 8.1.7 builds in 1.35 s instead of 1.19 s.
  Without `--scip` the graph is IDENTICAL (`graph_diff --attrs`) on click, go-chi and zustand.

## Consequences

- Five call tiers now. `scip` edges carry confidence 1.0 and count as callers wherever a `same_file` edge would. Their
  `tree_sitter_tier` says whether the plug-in alone would have found them.
- Recall now depends on an index the user makes, and its quality on the environment it was made in, which is why
  coverage is printed on every run.
- Java (scip-java) and TypeScript (scip-typescript) use the same overlay. Each language is graded before its precise
  edges are called measured.
- The value-flow gap is unchanged by this record.
