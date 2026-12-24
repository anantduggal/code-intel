---
name: review-with-code-intel
description: Review a code change (a PR, a branch, a diff) by querying the code-intel graph in a loop. First the change, its flags and the code a level or two around it, then deep hypotheses about how the change can break, each decided by more queries, then judgement. Use it for every review where code-intel's tools are available.
allowed-tools: Bash(code-intel review-context *) Bash(code-intel review-findings *)
---

# Review a change with code-intel

code-intel knows this repository's symbols, calls, references, history and checks. Query it in a LOOP, for every code
question, from the first step to the last: callers, definitions, impact, contracts, tests. Never judge code outside
the diff from memory or a guess. Use the tools you are given and skip one that is absent, except code-intel's
review context: step 1 says where to get it. (The MCP server serves the other tools named here with
`CODE_INTEL_TOOLS=core,advanced,coupling,detect_changes,diff_impact`.)

## code-intel's review context for this change

code-intel ran this when the skill loaded, for the range in `CODE_INTEL_REVIEW_RANGE` (all that a pull
request of this branch would hold, uncommitted work too, when that is unset): every flag it raised, each whole, with nothing cut for length. It opens with `## CODE-INTEL FLAGS:`.

!`code-intel review-context --all --format markdown`

Begin your answer with one log line: `code-intel context: ` followed by the first line of the context above. If the
context is not there (an error or a policy note in its place), begin with `code-intel context: MISSING`: the review
is then invalid, so say so and stop. If it covers no change, or not this one, run `code-intel review-context
BASE...HEAD --format markdown` for this change's range first (or call `review_context`), and log its first line instead.

## code-intel's own findings for this change

code-intel's review of this change raised these, numbered F1, F2, ... in its order, each with all its evidence (from
the stored review output in `CODE_INTEL_REVIEW_FINDINGS`). It opens with `## CODE-INTEL FINDINGS:`.

!`code-intel review-findings --format markdown`

Your second log line is `code-intel findings: ` followed by the first line of the list above, or
`code-intel findings: MISSING` when it is not there. You are checking code-intel against the code, not taking it on
trust. Answer EVERY numbered finding: query code-intel and read the lines until you can decide it. Then give it one line
in a section `## code-intel findings` of your answer, before your own:
- `F<n>: CONFIRMED (path:line) <what breaks, for which input or caller>`;
- `F<n>: REFUTED (path:line) <the code that shows it cannot happen>`.
Leave no number out, and decide none without a line of code. A CONFIRMED finding also goes into your final report
(step 6).

1. **code-intel's review context, first.** Read the context above before judging anything: the changed symbols, and
   every flag code-intel raises with its proof and code. If your prompt also holds a review context (it opens with
   `## CODE-INTEL FLAGS` or `## FLAGGED PLACES`), read that too. Then read the diff hunks, and the old version of
   anything rewritten or moved.
2. **Outside the diff, one or two levels.**
   - `callers` of each changed symbol, and `impact` with `max_depth=2` for a public symbol or a hub. Its callers
     follow every reference: calls, imports, subclasses, type uses;
   - `impact` with `direction="callees"` and `max_depth=1` for what it calls, with code;
   - `context` for one symbol's surroundings: callers, callees, parents, subclasses, type uses.
   Read the lines returned, not whole files.
3. **code-intel's flags.** The flags from `review_context` cover the shallow classes: signatures, async, None returns,
   exceptions, required fields, config keys, repo rules. Check each flag's proof lines. At confidence >= 0.9 a flag is
   a graph fact: confirm it, don't re-derive it. `section` says where it belongs (in-pr, pre-existing or design).
   When the review context has a section headed `## Peers and contracts`, it holds facts outside the diff: what the
   repository's functions the change calls raise or return (None included), how other code calls them, and the other
   code that reads or writes the data the change touches. Check first any call that breaks a contract shown, and any
   reader or writer the change should have updated with it.
4. **Can you break it?** Spend most of the budget here. For each changed behaviour, work through the angles that can
   apply. Each hypothesis names the scenario that breaks it: the input, the state, and the order of events.
   - (a) **Invariant.** What must stay true? Find every reader and writer of the state it touches: start from those
     in `## Peers and contracts`, then `impact` on the field or attribute, and `search` for a column, key or table
     name. Which of them can now see the invariant broken?
   - (b) **Equivalence.** For a refactor or moved logic, is the new code equivalent to the old? Find the input where
     they differ: NULL or empty, case, duplicates, ordering, pagination, time zones, rounding. Logic moved between
     layers (application code to a query, client to server) is where this usually breaks.
   - (c) **Concurrency.** Two requests at once, a retry, an async interleaving, a double submit: which order breaks it?
   - (d) **Partial failure.** It fails halfway: what is left half-written? Is there a rollback? Is a retry idempotent?
   - (e) **Caches.** Who invalidates what this changes? Where does a stale read survive?
   - (f) **Data.** What do existing rows hold? A default on old rows, a backfill, NULLs in a new column, old formats.
   - (g) **Domain.** Is the result right, not just computed? In statistics or experiment code, check that:
     - a unit's assignment stays the same every time;
     - exposures are counted once;
     - the denominators and the variance are the right ones;
     - the sample ratio holds.
   - (h) **History.** Does it undo a past fix? Use `why` on what it touches.
5. **More queries until each hypothesis is decided.** Run the query that could disprove it:
   - `callers` or `impact` of that exact symbol;
   - `context` of one site;
   - `why`;
   - `coupling` for files that usually change with this one;
   - `tests_for`.
   Mark each hypothesis:
   - CONFIRMED: give the scenario and the lines that make each step of it happen;
   - DISPROVED: give the result that refutes it;
   - UNSURE: say what would decide it.
   One counterexample refutes. A hypothesis is not queried again once decided.
6. **Judgement.** Report three sections: bugs in this PR, bugs already there, and design. Put code-intel's CONFIRMED
   findings in them beside your own. Rank each section by true risk: what breaks, how likely it is, and how wide
   (`impact`: the callers and entry points it reaches). Do not rank by who found it, or by how sure you were at
   first. Each finding gives:
   - its severity, `path:line`, the breaking scenario in one or two sentences, and a fix;
   - evidence rows `{"kind": "caller|callee|test|diff", "path": ..., "line": ..., "symbol": ..., "fact": ...}`. Here
     `path:line` is a site code-intel returned (each symbol line in a reply carries one), `symbol` is the symbol as
     code-intel names it, and `fact` is the flag id when the row comes from a flag.

   A claim about code outside the diff with no such row is UNVERIFIED. Say so; don't drop it.

Budget: about 15-30 calls, most of them in steps 4-5. Prefer one call with depth over many single hops. If a result
says it is partial or unresolved, confirm it with a read.
