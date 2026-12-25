# 0181. A review starts from any graph that is kept for the repository

**Status:** Accepted (`code_intel/review/built.py`, `code_intel/review/snapshot.py`, `code_intel/review/link_order.py`). Refines
[0087](0087-refresh-review-snapshots.md).

## Context

`code-intel build` and each question after it keep a graph under `.code-intel/graphs`. A review did not look there: it started from its own cache alone, and
in it only from an ancestor. So the first review of a project built the base commit whole although its graph was there. In saleor that was 67 seconds.

[0087](0087-refresh-review-snapshots.md) had left the stored graph out for a reason: the store keeps one link for each caller and callee, and a review asks of
single calls.

## Decision

- **A stored link says what each link that it stands for said** (`calls`), and one from a class to its bases which base it is (`nth_base`). Opened again, a
  stored graph has the links that the build made. An incremental build derives the links to overriding methods from these single calls, too, so the three
  notes that the store kept for that alone (`own`, `dispatched`, `dispatch_places`) are gone.
- **The order asks only what a symbol or a link says itself**: the pass that finds it, the file, the place in the text. A graph that is built, one that is
  updated and one that is read from the store all go through `in_order`, so a review names the same first users from each.
- **What differs is known by file.** A build notes the state of every file that it read, whichever branch it was on and whatever was not committed. Those
  that the wanted commit has otherwise go to the update that a review has had for its changed side.
- **The kept graph with the fewest such files is taken**, of builds and of reviews. It need not be an ancestor: an update goes in any direction.
- Another graph format, other languages, filters or checkers, and a graph of several repositories are not taken.

## Alternatives

- **Let each check of a review read all places of a joined link.** A joined link has one set of marks for all its calls: a call through the type and one
  through a value in Go gave a finding that was false, and in Python a true one was lost.
- **Store the links in the order of the build.** An update would have to keep that order, too, and each language adds its links in its own way.
- **Only an ancestor of the commit.** A graph that was built on the branch itself is then of no use to its base.

## Evidence

One run each on a laptop, the first review after `code-intel build` on the base commit: seconds until the graph of the base is there, beside a whole build of it.

| Project | From the built graph | Whole build |
| --- | --- | --- |
| pytest | 0.8 | 10.3 |
| kysely | 0.9 | 7.6 |
| caddy | 1.2 | 7.1 |
| cli | 2.5 | 19.3 |
| typeorm | 3.7 | 21.8 |
| saleor | 5.3 | 66.7 |

The links of both sides were those of whole builds, one by one and in their order, and so was the report.
`test_review_from_any_graph.py` holds it for Python, TypeScript, Go and Rust.

## Consequences

- The database gets larger by what the joined links say: 3 to 6 % in cobra, pytest, kysely and cli, 18 % in ky, which is small and calls the same few
  functions many times. The seconds of a build did not change beyond their spread (medians of 5 builds, -4.1 to +0.8 %).
- What a function uses is listed in the order of its text, no longer pass by pass.
- A pass that adds links has to give them a place, or a review shows them by the line of the symbol that has them.
