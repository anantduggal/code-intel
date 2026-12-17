# 0072. Confirmed dead means nothing refers to it; what only dead code refers to is unreachable

**Status:** Accepted. Extends [0070](0070-dead-code-oracle-design.md) and [0071](0071-dead-code-dynamic-roots.md).

## Context

A symbol is dead when no live code reaches it. Two kinds of dead symbol need different action:

- **nothing refers to it.** No call, and no read of its name outside its own body. It can be deleted on its own.
- **only dead code refers to it.** Examples: the helper of a dead function, a method of a dead class whose name is read
  elsewhere, or a function whose name is read only inside dead code. It goes when the code that refers to it goes.
  Deleted alone, it leaves a dangling name in that code, which linters report and readers trip over.

The confirmed list mixed both kinds, and the second kind did most of the damage:
- Mixing them is what made "confirmed" disagree with every other tool. vulture, Skylos, ruff and knip report only the
  first kind.
- It is also where code-intel disagreed with a public, labelled dead-code benchmark (skylos-groundtruth, DEV rounds
  py-2026-12 and py-2026-12-r2). Of the 75 symbols code-intel finds dead only through dead code, 74 are labelled
  alive. The benchmark's rubric agrees with code-intel in principle: a reference from code that is itself clearly
  dead does not make an element alive, but only when the evidence shows that the referring code is dead. The
  labelers' evidence is a search for the name, which seldom shows that. Both kinds are dead. They differ in how
  quickly a reader can check the verdict, and in what must be deleted together.

## Decision

1. The pipeline keeps `dead_status: "dead"` for both kinds, so every consumer of the graph sees the same dead set as
   before. The kind is recorded in `dead_detail`:
   - `confirmed`: zero callers, and no read of its name outside its own definition.
   - `orphaned_chain`: every caller is dead, or it sits in a dead cycle, or its name is read only where it cannot
     run (inside dead code, or it is a method of a dead class).
2. The `dead_code` tool and `code-intel dead` share one data core. That core lists two tiers by default:
   - **Confirmed dead**: `dead_detail` other than `orphaned_chain`.
   - **Unreachable**: `orphaned_chain`, introduced as "only dead code refers to these: delete them together with it".
   The headline counts the tiers separately. The data gains an `unreachable` list and count; the
   `confirmed` list and count shrink by exactly that list.

   The pull-request report is unchanged: it flags a changed symbol whose `dead_status` is "dead", in either tier. A
   diff that leaves code reachable only from dead code has still added dead code.
3. Measurement reports both tiers. The skylos-groundtruth harness (`eval/dead/groundtruth.py`) scores:
   - `code-intel`: the confirmed tier, against the labels as published;
   - `code-intel+unreachable`: both tiers, from the same graph.

   Both arms are also scored against a secondary label set: the published labels, with references from dead code
   discounted under the rubric's own rule. Under that set, both tiers together are the arm the rubric matches.
   The planted, history and deletion oracles keep counting `dead_status: "dead"`, both tiers, as before.

## Alternatives

- **Call the second kind alive.** The published labels would agree, but the code is dead by reachability: by
  code-intel's own definition and by the rubric's rule for references from dead code. The planted and history
  oracles find real deletions among these symbols.
- **One list, ranked by kind.** One headline count would still mix the kinds. An agent deleting from the top would
  still reach chain members, and a consumer could not filter them out.
- **A new `dead_status` value.** Every graph consumer (the pull-request report, other tools, the oracles) would have
  to learn it: a contract change. `dead_detail` already carries the subtype.
- **Fold each chain under the dead code that refers to it.** This reads better, but needs a nested output. The
  evidence of each unreachable symbol already names its dead referrer.

## Evidence

- Tests: `code_intel/tests/test_dead_code_tiers.py`. Each kind lands in its tier; the tool lists Confirmed dead before
  Unreachable; the two tiers share one limit; the hints count both.
- skylos-groundtruth, DEV rounds only, definitions. Measured at code-intel e7b8c70, the branch as it merged (its
  commits landed unchanged as 6bedb76..66421f0). From the repository root, in the environment eval/dead/README.md
  sets up:

  ```bash
  python -m eval.dead.groundtruth fetch-bench --slug duriantaco/skylos-groundtruth
  python -m eval.dead.groundtruth fetch --round dev
  python -m eval.dead.groundtruth run --round dev --tools code-intel,code-intel+unreachable
  python -m eval.dead.groundtruth score --split dev --tools code-intel,code-intel+unreachable
  python -m eval.dead.groundtruth score --split dev --tools code-intel,code-intel+unreachable --overlay DIR
  ```

  The first `score` uses the labels as published (the default). The second scores the secondary set: `--overlay`
  reads a directory of `<round>.json` label corrections, which is kept outside this repository. (`--published` only
  adds the benchmark's own published scores of the competitors.)
  - published labels: the confirmed tier scores precision 0.71 (22/31), recall 0.96, F1 0.815; both tiers score
    precision 0.22 (23/106), F1 0.357;
  - secondary labels (references from dead code discounted): the confirmed tier alone has recall 0.31 (F1 0.431),
    and both tiers score F1 0.780.

  The published labels match the confirmed tier, and the rubric's rule matches both tiers, which is why both are
  measured.
- The planted, history and deletion oracles count `dead_status`, which this decision does not change.

## Consequences

- Deleting the confirmed tier breaks nothing that is still in the code. After the deletion, a rerun promotes the
  unreachable symbols those deletions orphaned. That is the same loop vulture users run.
- An agent that reads only `confirmed` sees fewer symbols. The unreachable ones are still listed, with the dead
  referrer named in their evidence.
- The graph is unchanged except for `dead_detail` values and the evidence text of the symbols that moved.
