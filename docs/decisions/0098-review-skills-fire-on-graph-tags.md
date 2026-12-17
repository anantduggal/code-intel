# 0098. Review skills fire on graph tags of the changed code, and load only when they fire

**Status:** Proposed

## Context

A review gets better when the model is told what to check for the kind of code in front of it: the callers of a
function that became async, the readers of a renamed field, where a config key is set. Every such checklist costs
prompt tokens and reading time on every review, though. Most changes touch one or two kinds of code, so loading
them all pays for checks that cannot apply. Matching skills by name, path or wording doesn't carry over between
repositories.

## Decision

A review skill is a short Markdown file in `code_intel/review/skills/`. Its frontmatter holds:
- `name` and a one-line `description`;
- `triggers`;
- `views`, each one a view this build renders (a check naming any other `[view]` fails at load);
- `replaces`, the per-class checklist kind it supersedes.

Its body is at most six checks. A trigger is data from a closed set of predicates:
- `tags_any`, `tags_all`, `flip` and `lines`, over a changed symbol's tags;
- `path_kind`, over the changed files;
- `fact`, over the graph rules that fired.

The keys of one trigger must all hold, and any trigger fires the skill. The tags form a closed, versioned
vocabulary, read at review time for the changed symbols only. They come from the two snapshots the review already
builds: `is_async`, decorators, bases, source lines and call edges. A changed file's module scope (its lines inside
no function and no class) is one more target, named by the file's path. It has no symbol tags, so only line
triggers fire on it: a key read at import time is still seen.

Matching reads frontmatter only; a body is read when the skill fires. `review --skills` gives the model the matched
skills, then the per-class checklists of kinds that no skill replaces, after every other part of the prompt. The
instructions therefore stay a cacheable prefix. The JSON report's `stats.plan` records what loaded and why.

What loads is the router's choice. It picks a tier from the change's features: none for a docs-, tests- or
generated-only change. It values each part (a skill, a checklist, a second draw, the checker) by the cost ledger, or
by a prior until the ledger has a row, and costs each part in tokens, seconds and dollars. Over budget, it drops the
least value per cost. The plan record, `code-intel.review-plan/1`, says what ran and why. Prices are an input: a
dollar budget with no price is recorded as not enforced.

Agents get the same skills one step at a time, through three opt-in MCP tools. `review_skills(ref)` names what
fires, a line each. `review_skill(name)` gives the checks. `review_view(ref, node, view)` gives one view, by the
review's fact ids. A skill's checks enter an agent's context only when the agent asks for them.

## Alternatives

- Tags at index time, in node metadata or a column. Queryable, but every tag change would change the pipeline, and
  with it the content key of every cached graph. Rejected.
- Skills as code predicates. More expressive, but a harvested skill could then run code. Rejected.
- One prompt with every checklist. No routing cost, but every review pays for every kind. Rejected.
- Per-class checklists alone. Kept, for the kinds no skill covers yet.

## Evidence

The [skill specs](https://github.com/anantduggal/code-intel/blob/main/code_intel/tests/test_review_skills.py) run on a
synthetic package. Each planted change loads its own skill, on the right symbol, and nothing else:
- a function made async;
- a new field on a dataclass;
- a renamed environment key;
- a changed YAML file.

Plain logic, a non-model class attribute and a model's method load none. Each tag lands on the one planted function
that shows it. A malformed skill fails at load. These specs establish behaviour only. Whether the skills raise
judged catches per dollar is measured as a paired review comparison, and the router uses that ledger to stop
loading a skill that does not pay.

## Consequences

The graph, its build and its cache key are unchanged. A review without `--skills` builds the prompt it did before.
Adding a skill is adding a file. Adding a tag is a vocabulary version bump. Repository-local skills are not read:
they would put untrusted text in the prompt.
