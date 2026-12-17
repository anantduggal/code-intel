# 0097. The review hands a model review facts with ids, and marks what it proved

**Status:** Proposed (`code-intel review`, `code_intel/review/facts.py`, `code_intel/qa/test_runs.py`).

## Context

`code-intel review` is becoming a model driving code-intel. The deterministic pass is the evidence, and the model
writes the issues. Two things decide whether the model does better than reading the diff alone:
- **What it is shown.** In an agent miss analysis on a private set of Python PRs, cross-file bugs were missed mostly
  because the file was never opened: the gold file went unread in 76 of 85 cross-file misses, and one bug sat two
  calls from the change. An agent told to call code-intel only "when a contract question says yes" made 0 code-intel
  calls in 7 of 7 sessions.
- **What it can be held to.** An issue's severity should come from evidence, not from the model's own score. So the
  review must tell a claim the model cites from one code-intel proved.

The report listed callers per changed symbol only as counts. Callers of callers were not listed at all. A test run
(`--run-tests`) reported only pass-to-fail regressions, and ran the base before the head even when no test could run
there.

## Decision

The report gains `facts[]`. Each fact has an id that names its place, a kind, the changed symbol it is about, path,
line, the code there or what a test run showed, a few words on what code-intel established, and `proof`:
- `caller:path:line` gives the call sites of each changed symbol to depth 2, outside test code, nearest first. That
  means depth 1 before depth 2, then sites outside the diff, the 15 nearest per symbol. A depth-2 fact names the
  wrapper it goes through. A site that a `broken-call` finding binds as failing is `proof`.
- `test:<test id>` gives the 5 closest tests code-intel's selection finds for each changed symbol. With
  `--run-tests`, a test that passed at the base and fails at the head, or cannot even import at the head, replaces
  its selection fact and is `proof`.
- `result:path::name` comes with `--run-tests`. It means a changed function returned something else on an input the
  tests gave it at both sides. A pytest plugin records each call's arguments (per parameter) and its result (with
  `self`'s attributes for a method), and the two sides are matched on the parameters both have. It is a fact, not a
  proof, because an intended change changes results too.
- `callee:path:line` gives the functions each changed symbol calls, to depth 2, at their definitions: what the
  changed lines rely on.
- `fix:<sha12>` (only when asked) is a recent fix commit whose lines the change deletes: a removed guard is often a
  fix coming undone.
- `doc:path:line` (only when asked) is a passage of the project's own docs that names a changed symbol, its
  paragraph (at most 8 lines), or the docstring of a changed public Python function or class, or of its module. All
  are read at the base. The search terms are the qualified names, plus bare names of 8 or more characters: the rule
  `code-intel why` uses for docs. A renamed symbol is searched by its base name, the name the docs use. Folders
  outside the repository can be searched the same way. A doc fact carries its passage, ranks by how many changed
  names it mentions and then by kind (design records first, changelogs last), and is capped at 2 per file, 10 in
  all and 6,000 characters. In the prompt block, doc facts are a section of their own, after the code, with their
  own cap of 5 passages and 4,000 characters. Without doc facts the block is unchanged byte for byte.

The same change gives the same ids on every run, so the grounding can check that a cited id exists. `as_lines()`
renders one line per fact, id first, for a prompt. The test run now runs the head first. When no selected test runs
there on a repository of more than 5,000 tracked files, it does not export the base, and a note that starts
`TESTS DID NOT RUN` quotes the error.

## Alternatives

- **Callers as counts only (before).** The model learns that callers exist, not where. Opening them is then the
  agent's choice, and the measured agent did not make it.
- **The model calls `impact` itself.** That only works when the call is forced: 0 calls in 7 of 7 gated sessions.
  Prefetching costs one graph walk per changed symbol and needs no model turn.
- **Callers to depth 3 or uncapped.** On a large repository a hub's depth-2 list runs to hundreds of sites. The cap
  follows the review recipe: open the 15 nearest and say how many were not opened.
- **A changed result as proof.** An intended change changes results, so it would make every behaviour change a
  blocker.
- **Docs read at the head.** The head is what the change says about itself. A change that edits a doc to match its
  code would then justify itself, and the diff already shows that edit. The base is what the project said before.
- **Docs in the same ranked list as callers.** A passage would then use up the block's code cap and budget, so
  adding docs could push a caller out. The paired measurement could not then tell a docs gain from a lost caller.
- **Run the base whenever the head cannot run.** On a small repository it still runs, because a test that passed at
  the base and cannot import at the head is the change. On a large one, exporting the base to watch the same import
  error fail costs minutes and proves nothing.

## Consequences

- The JSON report grows by `facts[]`, an addition, so every `review/1` reader keeps working. A caller walk to depth 2
  per changed symbol adds a graph lookup per caller, with no model call and no file read beyond the calling line.
- A doc fact shows intent, not a defect. A review that cites only docs is a design point, and its severity does not
  rise from it.
- A model review can cite `caller:…`, `test:…` and `result:…` ids. The grounding can drop a citation of an id that
  is not in `facts[]`, and severity can follow `proof`.
- `--run-tests` executes the repository's tests with a profiling hook in the test process, so it stays opt-in. Its
  trace holds reprs of the tests' arguments and results. They go into the report and, with a model review, into the
  model's prompt, like the diff.

## Evidence

- Specs: `code_intel/tests/test_review_facts.py` covers caller order and depth, the cap, a non-binding call as
  proof, test facts, a regression as proof, a changed result while the tests still pass, an import break as a
  regression, the large-repository skip, the JSON shape and `as_lines`. `code_intel/tests/test_review_docs.py`
  covers doc facts: read at the base, the paragraph, short bare names, docstrings, a docs folder outside the
  repository, a renamed symbol, ranking, the separate block section with an unchanged code part, its caps, and the
  passage given to a verifier. The run-tests specs in
  `code_intel/tests/test_qa_test_runs.py` keep their behaviour.
- On 60 click bug-introducing commits (DEV, located catch@5, UNAUDITED), the evidence-only findings listed ahead of a
  model's review added 5 catches and lost none (p 0.062 exact). The measurement of a model fed
  these facts is pending.
- History facts, on the same 60 commits: a recent fix commit whose lines the change deletes was right 4 times in 36.
  Peers (a guard most sibling functions have) were right 0 times in 7, so peers are not facts, and history facts are
  given only when asked.
