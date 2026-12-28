# 0182. A review without checks does not look for who is dead

**Status:** Accepted (`pipeline/dead_code.py`, `code_intel/review/snapshot.py`, `code_intel/review/one_reader.py`). Refines
[0087](0087-refresh-review-snapshots.md) and [0181](0181-a-review-starts-from-any-graph-that-is-kept.md).

## Context

A review by an agent begins when the graphs of both sides are there, and the last step of a graph is the search for who is dead, that is, which code nothing in use
leads to. The agent waited for all of it, although nothing that it is told rests on what the search ends with. It hears where somebody from outside comes in:
`changes()` names the entries that lead to an edit. In such a review only code-intel's own checks read who is dead, and what they find stands in the JSON; the
terminal shows none of it, and a review there runs no checks.

## Decision

- **The search has two halves.** `ways_in` finds the entries that are declared, the handlers of frameworks and the exports, and what is deprecated.
  `who_is_dead` gathers the links and finds what nothing in use leads to. `detect_dead_code` is both, for whoever builds or updates a graph. With
  `judged=False` it is the first one, and each symbol with a way in has the reason that it has after both; one that is deprecated has none, as after both.
- **One switch rules both**: a review that makes no checks does not look for who is dead. With `--format json` and `--out`, and without an agent, both halves
  run, as before.
- **A graph is kept with that word.** One that does not say who is dead is good for a review that does not ask, and as the start of an update, which never takes
  that over and works it out again only for who asks. Who asks finds it out from the kept graph, without building it again, and keeps that.

## Alternatives

- **Hand the graph over before the whole search.** Tried on 20 changes: in 5 of them the list of what the change alters lost entries that lead to it.
- **Do the second half beside the agent.** Built and measured: the agent began as soon, but the longest single search of a program that played the agent took 4.4
  seconds in place of 1.6 in one project, 2.9 in place of 1.9 in another, and was no longer in the third; and the graph had to be written a second time. Nobody
  read the result.

## Evidence

Measured on one Mac with 10 cores, other work running (load 7 to 22), with a program in place of the model. Seconds from the start of a review, with the graph of
the base already kept, until its agent was asked. Two runs each, beside `12f137ba`, the last state before a review in the terminal ran no checks:

| Project | Before | After |
| --- | --- | --- |
| Python, 5,500 files | 62.1, 59.2 | 59.0, 60.1 |
| JavaScript and Rust, 25,300 files | 94.7, 82.0 | 81.8, 71.7 |
| Python, 5,800 files | 36.6, 37.0 | 30.4, 29.9 |

The part that is left out takes 5, 12 and 5 seconds of the processor there. In the first project the two runs show no clear gain, and in the second two runs of one
version lie 10 and 13 seconds apart, so the size of the gain is uncertain there.

On 603 changes, 345 of them in 14 real projects, the list of what the change alters is the same as before, and so are the checks and both graphs with their links when
they are asked for afterwards.

## Consequences

- Who reviews in the terminal and then runs a review with checks that needs one of the same graphs waits once for what was left out: the files of that side are
  unpacked and searched.
- A new check that reads `dead_status` runs only where the checks do. What an agent hears must not read it: `test_review_without_who_is_dead.py` holds that for the
  list of the change, `context`, `callers` and `impact`.
