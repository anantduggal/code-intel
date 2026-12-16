# 0035. `why` reads local git history at query time

**Status:** Accepted (`code-intel why`, `code_intel/advanced/why.py`).

## Context

"Why is this code like this?" is asked whenever code is about to change, and the graph only answered what the code
is and who uses it. The answer lives in the history: the commit that introduced the lines, the commits that
changed them, their PRs and tickets, and the reasons their messages give.

The earlier intent layer (`code_intel/intent/`) kept commits, PR text and comments in a hosted vector index. Its
three tools need the `intent` extra and `PINECONE_API_KEY`, and two of its sources need Linear and Notion keys. So
a default install had no answer to the question at all.

## Decision

- `why <symbol>` (CLI, and an opt-in MCP tool) reads the repository's own git history when it is asked, with no
  network and no build stage.
- `git log -L <start>,<end>:<path>` gives every commit that changed the symbol's current lines; the oldest one
  introduced them. It is the default because it is exact.
- `git blame` of the same lines runs in parallel. It ranks the commits by the lines each still owns, and it is the
  answer when the history walk hits its timeout (5 s by default).
- PR numbers come from squash subjects (`... (#123)`), and from the `Merge pull request #N` commit that brought a
  commit into the branch's first-parent history: one `git name-rev` call for every commit shown.
- Issue and ticket references, and the sentences that state a reason, are parsed from the messages.
- Mechanical commits (formatters, typing passes, typo fixes, `.git-blame-ignore-revs`) are folded into one line,
  and blame skips the listed shas.
- Comments that say why (in or just above the symbol) and docs that name it (`git grep`) are added.
- Every line of the answer cites a commit, a PR or issue number, or a `file:line`.

## Alternatives

- **Rationale records built into the graph and the search index.**
  - Every build would pay blame and history for every symbol. A question pays for one symbol.
  - The records would go stale between builds, while history read at query time already includes the latest
    commit.
  - Batch consumers (module docs, PR comments) can call `code_intel.advanced.why.why()` directly. A stored layer can
    come later, if one of them needs it.
- **The hosted vector index of the intent layer.** It needs keys and the network, and a default install must not.
  Semantic search over commit text answers a different question ("which commit talked about X?"), not "what shaped
  these lines".
- **Blame only.** It is cheaper, but it sees only the commits that still own a line. On 100 random symbols per repo,
  it finds 75% (click) and 82% (rich) of the commits `git log -L` lists. Its oldest commit is the true introducing
  commit for only 72% and 79% of them. `git log -L` gives 100% by construction, and on these repositories it never
  hit the timeout.
- **A per-commit `rev-list --ancestry-path --first-parent` walk to find the merging PR.** It cost 103 ms per call
  on click. It also misses every commit that came in through a merge's second parent, because the two options
  together keep only first-parent descendants: 84 of the 405 commits shown on click. It stays only as the fallback
  on a detached HEAD, fixed to intersect the two sets.

## Evidence

Measured on pallets/click @874ca2b (2,291 commits) and Textualize/rich @43d3b04 (4,152 commits), with 100
functions, methods and classes per repo drawn at random (seed 11). The oracle is `git log -L` with no timeout. The
bars were written before the first run. The commands, bars and full table are in
`eval/why/README.md`: `python eval/why/oracle.py`, `eval/why/latency.py` and `eval/why/github_prs.py`.

| | click | rich |
|---|---|---|
| Answers from the full history at the 5 s timeout | 100% | 100% |
| Cited commits that are in the oracle | 0.998 | 0.995 |
| "Introduced by" equals the oracle's oldest commit | 100% | 100% |
| Substantive commits listed, recall@8 | 1.000 | 1.000 |
| PR numbers right, vs GitHub's commit → pulls API (25 commits per repo) | 13/13 | 17/17 |
| Latency per call, p50 / p95 (normal priority, 1-min load 19-30) | 174 / 339 ms | 148 / 244 ms |

- **Recall@8 as pre-registered** counts folded mechanical commits as not listed. It is 0.70 on click (a miss
  against 0.95; 23% of click's commits on these symbols are mechanical) and 0.98 on rich.
- **The merge lookup:** `name-rev` and the corrected per-commit walk return the same PR for all 405 commits shown
  on click. Fixing the walk raised the PRs attached on the click sample from 94 to 178.
- **Repository facts** (branch, ignore-revs, merge style, shallow) were 59 of 215 ms per call when read on every
  call. Cached per HEAD, and without the per-commit walk, a call takes 73 ms in the same profile.
- **Tests:** `code_intel/tests/test_advanced_why.py`, on a crafted history:
  - a squash PR, a merge PR and a detached HEAD;
  - `.git-blame-ignore-revs`, the timeout fallback and a shallow clone;
  - why-comments, an ADR mention, the MCP tool and the CLI.

## Consequences

- The cost grows with the file's history, not with the repository's size. The timeout bounds it, and the blame
  fallback says so in the answer.
- PR descriptions and review threads are not read: they need the network. They will be an opt-in, cached step,
  keyed by the PR numbers this already finds.
- Reasons that exist only in a PR description or a ticket are missing until that step exists.
- A shallow clone (a CI default) has little history to read. The answer says the clone is shallow, so a short
  history is not taken for the whole one.
