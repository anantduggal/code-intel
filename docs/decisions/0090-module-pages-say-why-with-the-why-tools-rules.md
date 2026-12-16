# 0090. Module pages say why each change was made, by the `why` tool's rules

**Status:** Accepted (`code_intel/synthesis/module_docs.py`, `eval/docs_facts.py`). Extends
[0013](0013-generated-docs-regenerate-fully.md): the history section stays a function of the module's own commits.
Extends [0035](0035-why-reads-local-git-at-query-time.md): its rules now also run when the docs are generated.

## Context

A module page listed the subjects of the five latest commits that touched it. A subject says what changed; the
reason, the PR and the issue are in the rest of the message, which the page never read. `code-intel why`
([0035](0035-why-reads-local-git-at-query-time.md)) answers that for one symbol at query time, from blame and
`git log -L`. A reader of a generated page has no query to run. The page is also checked in and regenerated on
every merge, so whatever it says must not churn ([0013](0013-generated-docs-regenerate-fully.md)).

## Decision

- **Read the bodies in the same `git log`.** The one history read the pages already make now includes each
  message body.
- **Use `why`'s rules, imported, not copied:** `reasons()` for the first sentence that states a reason,
  `parse_refs()` for issues, `is_mechanical()` to leave formatting and typo commits out, `_SQUASH_PR` for a
  "(#N)" subject. A new public `why.merge_prs(cwd, shas)` gives the "Merge pull request #N" merge that brought a
  commit in. A page and `code-intel why` then agree on every commit, and a fix to a rule reaches both.
- **One PR lookup for all pages.** A pre-pass selects every commit the pages will show, then asks `git name-rev`
  once, not once per page. Only the documented repository's own commits are asked about.
- **"Introduced in" only from a complete history:** none in a shallow clone, or when the history limit cut the read
  short.
- **Every claim is a checked fact.** Each commit cited goes into `docs.json` as a `history` fact. `eval/docs_facts.py`
  grades it against git, not against the page's own reading:
  - the commit changed a file now in the folder;
  - its message holds the quoted reason;
  - for "Introduced in", no earlier commit changed the folder's files.

## Alternatives

- **Call `why()` for each symbol on a page.** On click a call takes 174 ms at p50 (0035's latency row), and
  click's pages cite 137 symbols: about 24 s, against 0.7 s for the whole site. A blame answer also moves whenever lines
  move, which would churn pages that 0013 keeps still.
- **Copy the regular expressions into the generator.** Two copies drift. The first gap found already shows the
  cost: `why` misses PRs merged as "title (#N)" merge commits (40 of click's 605 first-parent merges). That fix
  will now reach the pages without a second edit.
- **Summarize the history with a model.** It is not deterministic and cannot be graded line by line. The pages
  already have an opt-in summarizer hook for prose.
- **Weight owners from the module's own latest change instead of HEAD.** Not needed: moving HEAD's date multiplies
  every author's weight by the same factor, so the owner ranking cannot change. A test holds the page byte-identical
  when a commit lands in another module.

## Evidence

- **Graded by `eval/docs_facts.py`.** History facts verified:
  - code-intel at 90a57f2: 114 of 114;
  - click 8.1.7, a full clone of 1,520 commits: 69 of 69.
  Commands are in [Generated docs](../generated-docs.md#how-accurate-it-is). A test makes the grader fail each
  kind of wrong claim: an unknown sha, a misquoted reason, a false "introduced", the wrong folder.
- **What the column holds depends on the project.**
  - code-intel: 58 of 90 listed changes state a reason, and 0 have a PR (a linear history).
  - click: 1 of 57 states a reason, and 21 have a PR.
- **Cost on click.**
  - Reading the bodies: 0.03 s for `git log` with or without them (median of 5).
  - `docs --dry-run`: 1.21 s on main against 1.64 s with this change (median of 5, at load average about 15).
  - In-process, generating the site takes 0.71 s. `merge_prs` is 0.29 s of that, almost all of it git process
    start-up.

## Consequences

- Pages from repositories that write reasons in their commit messages say why. Terse histories get PR and issue
  numbers, and an empty column otherwise.
- The generator depends on `code_intel.advanced.why`, imported lazily, so `--no-git` runs never load it.
- A later change to `why`'s rules changes generated pages. That is intended: both stay in agreement.
