# 0181. A review starts from any graph that is kept for the repository

**Status:** Accepted (`code_intel/review/built.py`, `code_intel/freshness/made_here.py`, `code_intel/review/snapshot.py`, `code_intel/review/link_order.py`). Refines
[0087](0087-refresh-review-snapshots.md).

## Context

`code-intel build` and each question after it keep a graph under `.code-intel/graphs`. A review did not look there: it started from its own cache alone, and
in it only from an ancestor. So the first review of a project built the base commit whole although its graph was there. In saleor that was a minute.

[0087](0087-refresh-review-snapshots.md) had left the stored graph out for a reason: the store keeps one link for each caller and callee, and a review asks of
single calls.

## Decision

- **A stored link says what each link that it stands for said** (`calls`), and one from a class to its bases which base it is (`nth_base`). Opened again, a
  stored graph has the links that the build made. An incremental build opens it, too, so each stage sees the links that it sees in a full build, and the
  three notes that the store kept for links to overriding methods (`own`, `dispatched`, `dispatch_places`) are gone.
- **The order asks only what a symbol or a link says itself**: the pass that finds it, the file, the place in the text. A graph that is built, one that is
  updated and one that is read from the store all go through `in_order`, so a review names the same first users from each.
- **What differs is known by file.** A build notes the state of every file that it read, whichever branch it was on and whatever was not committed. Those
  that the wanted commit has otherwise go to the update that a review has had for its changed side.
- **The kept graph with the fewest such files is taken**, of builds and of reviews, and of two that are as near the one used last. It need not be an
  ancestor: an update goes in any direction.
- Another graph format, other languages, filters or checkers, a graph of several repositories and one with the calls of an index (`--scip`) are
  not taken. Nor is one from before the project's first TypeScript: it does not know of these files.
- **A review uses only graphs that were made here** (`code_intel/freshness/made_here.py`). What a review says rests on its graphs, and what lies in
  `.code-intel/` need not have been made by the user. A build and a review note each graph that they made in the git folder that all worktrees of the
  repository share, where nothing that is checked out can write. What git holds of the folder does not say who made it. A note binds the name of a
  graph to its content. The note on a build holds each file that it wrote.
- **A build takes over from an earlier one only what the note of that one names, as it was written.** Apart from stored vectors and the answers of
  services, nothing of a graph without a note goes into a build: it starts from the last noted graph that is kept where it writes, else it is a whole
  one. The rule names what may come in, not what may not: such a list would never be whole. Vectors and answers are handed on by the names that a
  build gives them: a service would be paid for each again. No link of the code comes from them, though a search ranks by the vectors. They are kept
  to save work, so a file of vectors that is not what a build stores, a row of numbers for each symbol, counts as none.
- **Where nothing can be noted**, as in a `.git` that is read-only, builds update what is there, and reviews use only what was noted earlier, else they
  build their own. Where one program may not
  write in `.git` and another may, as in a sandbox and beside it, the second updates from the last noted graph, which stays for that. A copy of a noted
  graph is noted. A cache folder that a caller names is the caller's.
- **The GitHub Action carries the notes in the same cache as the graph.** GitHub lets no run for a pull request write a cache of the default branch,
  unless a workflow allows it with `cache-mode`.
- **Which code is not used, a review finds out itself**, on a graph that it takes as it is, too. A build asks joined links, where one that names a
  method and one that may run it are the same link, and can come to another answer; what a review says must not depend on the graph that was there.
- **Where no update leads from the base to the changed side, the nearest kept graph is asked** before the changed side is built whole.

## Alternatives

- **Let each check of a review read all places of a joined link.** A joined link has one set of marks for all its calls: a call through the type and one
  through a value in Go gave a finding that was false, and in Python a true one was lost.
- **Store the links in the order of the build.** An update would have to keep that order, too, and each language adds its links in its own way.
- **Only an ancestor of the commit.** A graph that was built on the branch itself is then of no use to its base.

## Evidence

One run each on a laptop, at `685fb931`, the first review after `code-intel build` on the base commit: seconds until the graph of the base is there, beside a whole build of it.

| Project | From the built graph | Whole build |
| --- | --- | --- |
| pytest | 0.7 | 9.6 |
| kysely | 0.7 | 7.0 |
| caddy | 1.1 | 8.9 |
| cli | 2.4 | 15.5 |
| typeorm | 2.9 | 20.3 |
| saleor | 4.1 | 58.2 |

The links of both sides were those of whole builds, one by one and in their order, and so was the report.
`test_review_from_any_graph.py` holds it for Python, TypeScript, Go and Rust.

## Consequences

- The database gets larger by what the joined links say: 3 to 6 % in cobra, pytest, kysely and cli, 18 % in ky, which is small and calls the same few
  functions many times. The seconds of a build did not change beyond their spread (five projects, the median of five paired differences each, -0.4 to +1.8 %; single pairs up to 17 % either way).
- What a function uses is listed in the order of its text, no longer pass by pass.
- A pass that adds links has to give them a place, or a review shows them by the line of the symbol that has them.
