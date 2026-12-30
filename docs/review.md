# Code review with the graph (`code-intel review`)

`code-intel review` reviews a change with the code graph. It builds the graph of both sides of the diff in memory
(cached by git tree) and compares them, so every finding is a fact about the code with `path:line` evidence,
including the call sites in files the change never touched. It needs no graph database: it reads both commits from
git. An exact cache hit reuses that tree. A review by Codex in the terminal shows nothing of what code is unused, so it leaves that
out of the graphs that it keeps, and the next review that needs it adds it once. For a missing base, review starts from the graph that the fewest files differ
from, of all that are kept for the repository: those of earlier reviews, and those of `code-intel build` and of the
questions since, on any branch and with uncommitted edits, too.
For a missing head, the checks in `code-intel pr` and `code-intel prepush` first try the report's graph. They verify that it was built
here with the same settings and that its inputs match the commit or open edits under review. If no matching graph is available,
review applies the diff to a private copy of the base, even with `--no-cache`.

Run `code-intel review main...HEAD --no-model --verbose` to see which trees were reused or refreshed
and why a full build was needed. Review can refresh edits in every language: Python and TypeScript by file, any other by
reading all files of that language again. Where no graph of the same version and settings is kept, or after a configuration
change or a large edit, a full build is still needed. A review starts only from graphs that were
made here: each build and each review notes what it made in the repository's git folder (`.git/code-intel/made-here`), by name
and content. A review does not use a graph that came from elsewhere. Where `.git/code-intel/` and `.code-intel/` can be
written, a build or a question does not update such a graph either: it starts from the last one kept that was made here, else it
builds whole, once. A CI job that carries `.code-intel/` from run to run carries `.git/code-intel/` with it, as the
[GitHub Action](pull-requests.md) does; without it, each run builds whole.
`CODE_INTEL_REVIEW_AT_ONCE=1` opts into independent workers for distinct commits. This can use the
memory of two builds at once. See [the snapshot decision](decisions/0087-refresh-review-snapshots.md).

By default a model reviews the change: a Claude model over those facts, and code-intel checks every issue it raises, or,
where you are logged in to Codex, a Codex model that gets the change and searches the project through the graph
([below](#the-model-review-the-default)). `--no-model` runs the graph checks alone, offline, for CI. `main...HEAD` is
what the PR shows; `A..B`, `A` (against the working tree) and no range at all work, too:

```
$ code-intel review main...HEAD --no-model
✖ ERROR   broken-call               src/click/_base_utils.py:7  (confidence 0.95)
    9 call(s) of `_split_opt` no longer match its signature
    `_split_opt` takes `(opt, sep)` (was `(opt)`); 9 call site(s) would raise TypeError, 9 in files this change does not touch.
      - src/click/core.py:1395: missing required argument 'sep'  [outside diff]
          prefix, name = _split_opt(name)
      …
    fix: Update the call sites listed, or give the new parameter a default so existing calls keep working.
    tests: tests/test_options.py::test_spec

✖ ERROR   removed-still-referenced  src/click/_compat.py:491  (confidence 0.95)
    `strip_ansi` was renamed to `remove_ansi` but 26 reference(s) still use `strip_ansi`
```

**Without a range it reviews all that a pull request of this branch would hold**: its commits since it left the branch it
goes to, and what is staged, not staged or new. What the other branch did since is not in it. `code-intel review HEAD`
reviews the uncommitted work alone.

That branch is the one that `gh pr create` was told, the one this branch follows (not its own pushed copy of the same
name), or the default branch of the remote; where git has not noted that one, `main` or `master`. `--base BRANCH` names
another. What is compared is said before a graph is built or a model is asked, and again in the first line of the output,
with each default branch that this branch has another number of commits against, as with a second remote, and the
`--base` that takes it. Where git knows no such branch, that line says so, and the uncommitted work alone is reviewed.

**`code-intel review --pr 123` reviews a pull request on GitHub**, yours or somebody else's, as it was last pushed. It is
read through the `gh` CLI. A review by Claude, or with an option that needs the graph's facts, leaves out what its title and text
name and accept, which still counts for `--fail-on` ([below](#the-model-review-the-default)), and checks them against the change. Commits that
your clone does not hold are fetched from the remote it belongs to; your branch, your files and what is not committed stay
as they are and are not part of the review.

Ranges: `A...B` (from the merge base, what a pull request shows), `A..B`, or `A` (the working tree against A,
untracked files included). Files of the project that git
ignores are not read, and of a file whose changes you hide from git (`git update-index --skip-worktree` or `--assume-unchanged`) a review
reads what git holds. The `Cargo.lock` of a Rust project is the exception: where git has none, the one in your folder is read, and counts if it fits the `Cargo.toml` files under review ([docs/rust.md](rust.md)). Output: `--format text|markdown|json`
(`json` is the `code-intel.review/2` report), `--fail-on high|medium|low|blocker|major|minor|error|warning|never`, `--min-severity`,
`--max-findings`, `--out`.
Typed in a folder of the repository, it reviews the whole change, as at the top.

The same findings appear in the pull-request report. `code-intel pr` (the comment) and `code-intel prepush` (the
comment's report, read locally) run the checks by default; `--no-checks` turns them off.

## The model review (the default)

**What you did on purpose.** If the branch has an open pull request, the review reads its title and text by itself, from the event of the GitHub run or
through `gh` where you are logged in, and says so. The review by Codex with the graph reads them as a reviewer does, with the change. What this text, or a
comment that the change adds, says you did on purpose is no issue: it is listed below the issues, under LEFT OUT, with your words ([Choosing the model](#choosing-the-model) has the rule).

Every other review (by Claude, `--quick`, of a change without code, Codex with an option such as `--reach` or `--draws 2` or with `CODE_INTEL_CODEX_EXEC`, and Codex where the graph cannot be asked) leaves out an issue that the title and
text of your pull request name and accept. The text is read by itself where the pull request's last commit is part of what is reviewed, as it is with plain `code-intel review` on the branch: there is
nothing to type. A review of your open edits alone (`code-intel review HEAD`) does not ask: they are not in the pull request yet.
`--no-description` leaves the text alone. You can also give the text, from a file or, with `-`, from standard input:

```bash
code-intel review --description pr.md
```

In these reviews the search never sees the text, so it finds the same with and without it (only a prompt of your own shows it, if it has `{description}` in
it). Once the search is done, the model that reviewed gets the list of issues and the text, and is asked for each issue: do the author's
words name this very consequence, and accept it? "An empty cart gives `None` from now on, which the shop wants" does. "`total` is easier
to read now" does not, and neither does "all of this is on purpose". A yes counts only with words that stand in the text. What is left out
is not checked by the second model. The first line says how many there are, and they are listed with their grade, their place and those
words (`accepted` in the JSON). When the call fails, every issue stays and a note says so. It is one short call more, and none without a
description.

`--fail-on blocker`, `major` or `minor` does not count what is left out for a text that you gave with `--description`. What is left out
for a text that the review found by itself still counts, and a line says so: else whoever opens a pull request could also open the gate it
has to pass. In the review by Codex with the graph the same holds for what the change says itself, in a comment or in the docs, whatever text you
give. `error` and `warning` go by the findings of the checks, which no text takes away.

With no flag, a model reviews the change. Where you are logged in to Codex it is a Codex model, an agent that
searches your project through the code graph ([`--backend codex`](#choosing-the-model)). Otherwise it is a Claude model: code-intel gives it the
evidence and checks what it says, as the steps below describe. Before anything is sent, a line on stderr says which models
get the change and at which company, the ones that check the issues too. For Claude, ISSUES come first, then NOTES and a SUMMARY:

```
$ code-intel review 7a81527~1...7a81527
code-intel review 7a81527~1 (1ef22c0d2d) → 7a81527 (7a81527cb4)    12 file(s) · 38 changed symbol(s) · claude-opus-5-5 via claude + code-intel

1 issue: 1 high, 0 medium, 0 low

1  HIGH       src/click/core.py:1417  `Command._parse_args`
   When options share a storage name and only some are `multiple`, one shared `opts[name]` entry is built with the `multiple` flag of whichever param comes last, so the others get the wrong shape.
   evidence  diff    src/click/core.py:1417 `_parse_args`: param.name: v if param.multiple else v[-1]
             diff    src/click/core.py:3113 `_consume_value`: -        if value is not UNSET and not self.multiple: …
             callee  src/click/core.py:3242 `process_value`: value = self.type_cast_value(ctx, value)
   fix        Pick each parameter's value by its own `multiple` flag inside the `handle_parse_result` loop.
   proof      minor: no code-intel fact cited

NOTES
  - `Option.consume_value` was renamed to `_consume_value` together with the base: it now overrides `Parameter._consume_value` (src/click/core.py:4226)

SUMMARY
  1 issue: 1 high, 0 medium, 0 low · the model made 1 claim(s); 0 moved to NOTES as not grounded · …
```

1. **Evidence.** The model gets the diff and code-intel's facts about each changed symbol, each with an id it can cite
   ([below](#facts-a-model-review-cites)). Proofs come first, then direct callers with the code around the call. There
   are at most 40 facts, and anything the graph cannot know is stated: a route handler or other entry point reads
   "callers: unknown from the graph, not none".
2. **The question.** Before any issue, the model walks the changed functions, the riskiest first (at most 8), and
   writes down for each one what its callers and tests pass it and rely on, what the new code returns, raises,
   mutates or requires differently (also through what it calls, two or three calls down), and which caller,
   invariant or stored state that breaks. The walk is never an issue itself; `stats.model_walk` counts it per draw.
   Then the model reports a problem only when the change introduced it or made it reachable, it can
   name the trigger (an input, a caller or a state) and the wrong result, a behaviour change callers can see names who
   sees it, and the author would fix it. Style, naming, comments, type hints, missing tests, logging and "consider"
   remarks without a failing input are not issues. It reports every problem that passes, one defect each, then the
   next most likely up to 5, each with a 0-10 confidence (9-10 traced with a trigger, below 5 a suspicion). The
   confidence only orders issues that are as well proven as each other. It also says how severe each is (step 7). A problem the touched code already had is reported too, marked,
   and listed under BUGS ALREADY THERE. A review by Codex lists it among the issues, where its severity puts it, with "It was so before this change."
3. **Two draws.** The model is asked twice (`--draws`), and all that either answer reports is kept. Which of them report one
   failure the checker says (step 5).
4. **Grounding.** Each claim is checked against the graph. A claim whose file, line, symbol or caller the graph
   contradicts moves to NOTES as "not grounded (reason)". Only positive claims are checked:
   - a name from outside the repository, or one in a cut-off sentence, is unknown, not wrong;
   - a claimed caller holds when it reaches a changed symbol within 3 calls.

   A claim away from the change that names no changed symbol is pre-existing, and goes to BUGS ALREADY THERE.
5. **The other model family.** A second model (`--checker`: codex) checks every remaining candidate. It gets what
   the reviewer was shown (code-intel's facts about the change), the code the candidate's cited facts point at, every
   call site of the function it is about, 12 lines either side of its place at the base and the head, and the diff.
   For each candidate it answers, quoting the code: is the claim true (yes / no / unsure), how bad (major / minor), is
   it new or did the base already have it, can a listed call site pass the input it needs, and does an earlier candidate
   report the same failure with the same cause. Two that do are shown as one: the graver (step 7) keeps its words, its place and its
   grade, and what the other says stands under it (`also`), since either can name a case that the other does not. With
   `--checker none` nobody says it, and both are shown, unless they are the same words of the same place. A model's answer is
   not evidence, so it never removes a candidate. The prompt holds all it needs: it has no shell and is shown no file.
   Each call runs in a new home folder, which holds what a login needs and nothing else: links to the login and the
   `.env` file of your Codex folder, to `~/.aws` and to `~/.config/gcloud`, and the model provider you chose. So it has
   none of your rules, skills, MCP servers or other settings. A program of your provider's that prints a token starts
   with your own home folder; one that an AWS profile names (`credential_process`) does not. Of the variables named
   `CODEX_...` such a program sees only those for the login and those that your provider's settings name. What an
   administrator set for Codex on the whole machine, or in your ChatGPT workspace, still holds. The verdicts:
   - Confirmed: it stays an issue.
   - No, quoting code it was shown: it stays, marked DISPUTED with the quote, after the undisputed issues of its severity. A no
     without such a quote counts as unsure.
   - Minor: a major issue becomes minor (step 6). The checker can lower that, never raise it.
   - The base already had it: it moves to BUGS ALREADY THERE, a section of its own. A real defect no one caught is
     worth fixing.
   - No listed call site can pass its input, about a function that is not public and not an entry point, whose every
     call site the graph knows: it stays, minor, low and last, marked UNREACHABLE INPUT with those call sites as evidence.
   - Unsure, or no verdict: it stays, marked UNVERIFIED and counted.

   When the codex CLI is missing or gives no answer, the family that wrote the issues checks them. That is weaker, so the
   review says it (with `--verify` the findings stay unverified). codex takes your login from `auth.json`: one that it
   keeps in the system's keychain is not found, and the review tells you what to do. A codex older than 0.147 cannot
   switch off its tool for opening pictures: it is not asked, and the review says so. With `--checker none`, every issue
   says UNVERIFIED. Only evidence removes a candidate, and that happens in
   grounding (step 4).
6. **How well it is proven**, from the evidence, never from the model's own score (`proof`):
   - **blocker:** code-intel proved it (a test that reaches the change passes at the base and fails at the head);
   - **major:** the issue cites a code-intel fact (a caller, callee or test of the change);
   - **minor:** any other issue that survived.
7. **How severe it is** for the people who use the code (`severity`), which is another question than how well it is proven:
   - **high:** a wrong result without a word, a crash, lost data or a security hole, in an ordinary use;
   - **medium:** one of these in a special but real use, or an error message, a refused valid input or a clear slowdown in an
     ordinary one;
   - **low:** everything else that is true.

   The model says it for its own issues, by this rule. A finding of code-intel's checks has it from its rule: what a person sees
   when the rule is right. An issue without a grade says "not graded"; none is made up.

The most severe issues come first: high, medium, any that are not graded, and then the low ones. Each is shown whole, since a grade
can be wrong, and nothing is left out.

The answer has three sections: the ISSUES (bugs in this change), BUGS ALREADY THERE (real defects the change did not
introduce, from grounding or the checker: worth fixing, never dropped), and, with `--docs-context`, DESIGN NOTES. The
count line comes first, whatever the review found ("No issues found" when there is nothing); it counts the change's
issues only. A review by Codex has no list of its own for bugs already there: they are issues, say so, and are counted in that line.

`--format markdown`, the pull-request body, has:
- a table of the issues, then each issue with its evidence;
- the notes; what a check says alike of more than five names is one note, which names the options that show each;
- a last line for CI, which counts what is not older than the change: `<!-- code-intel-review: {"high":1,"medium":0,"low":0} -->`.

`--fail-on high|medium|low` exits 1 when an issue of that severity or worse remains, or one that is not graded; an issue that is older than the change does not count.
An error that code-intel's own checks prove and that the review by Codex gave no answer to counts, too: it stands in a note, and stderr names it. One that the review took back with a line of the project does not;
`--fail-on blocker|major|minor` when one is proven that well or better. In the JSON, `counts` has the severities and
`proof_counts` the other three.

### Reusing a completed agent review

The Codex graph agent keeps its six most recently used completed reviews beside
the graphs in `<repo>/.code-intel/review-cache`. A repeat in the same clone reuses
the saved answer if the change, files it could read, author text, and review
settings still match. The command reports when the answer was made and that no
model call was charged. Output options and exit gates apply anew, and JSON
recomputes code-intel's own checks.

Use `--refresh-review` to ask the agent again and replace its saved answer on
success. Use `--no-cache` to skip reading and writing both caches. Stopped,
refused, cut-off, and otherwise incomplete reviews are never saved.
`--refresh-review` has no effect with `--quick`, `--plain`, `--no-model`, or a
backend other than Codex. For a docs-only change, Codex reviews without the
graph and is asked on every run.

### Leaving out what the author has said

`--decider COMMAND` leaves an issue out of the review by Codex with the code graph when the author of the change has already said that very thing, in the description or in a comment beside
the place. The issue is then listed as meant, with the author's words. If the words stand elsewhere, the issue stays and shows them. An issue stays, too, where the small model
sees that it is about access, secrets or lost data.

COMMAND is a program of yours that asks a small model. code-intel brings none. To use it in every review, set `CODE_INTEL_DECIDER` to the same command. Give whole paths: it starts in an empty
folder, and code-intel never takes it from the project under review. It reads one JSON object a line and writes one a line:

```json
{"id": "1", "state": "...", "blocks": ["...", "..."], "questions": {"which 1": {"type": "choice", "instructions": "...", "criteria": {"r1": "...", "none": "..."}}}}
{"id": "1", "p": {"which 1": {"r1": 0.9, "none": 0.1}}}
```

`state` is the text that the questions are about. Where a row has `blocks`, they are the parts of that text; the first is the same in all these rows, so a program can read it once.
`p` has the chance of every option of every question, and those of one question add up to one. A question of the type `noul` has the options `true` and `false`. The
review waits for the program, at most 30 minutes, and asks the main model a few short questions more. An issue on which it has not answered by then stays; what it has answered counts. A program
that ends with an error, and an answer that is broken, leave nothing out. A note says so each time.
A completed answer is kept as described above, for the same command with the same files; if its model changes in another way, use `--refresh-review`.

### Choosing the model

- `--speed standard`, `--speed fast` or `--speed ultrafast` says how quickly Codex answers in this one review, also where it only checks what Claude found. Without it a review answers at the
  speed that you chose in Codex (`/fast`, `/ultrafast`), and at the standard one where you chose none. A quicker answer costs more: with `gpt-6.2-sol`,
  which reads a review with the code graph, `fast` is 2 times the standard price and `ultrafast` 3 times, and 6 times from 1 March 2027. So
  `--speed standard` is the cheapest. The review reads as much at each speed, so what it may cost grows with the speed too. Its first line says the
  speed and how many times the price that is, and the last line has the dollars. Where the model has no such speed with your login, it answers at the
  standard one, and both lines say so. The slower `flex` of your Codex config is not used.
- `--backend auto` (the default) takes the first that is there: Codex, when the `codex` CLI is logged in (`auth.json`,
  `CODEX_API_KEY`, or a service of your own in its config); the Anthropic API, when `ANTHROPIC_API_KEY` is set; the
  `claude` CLI. A review that needs the graph or a second answer (`--fail-on blocker|major|minor|error|warning`, `--reach`,
  `--draws 2`, `--checker auto` and others) goes to Claude first, and to Codex where there is no Claude. With `--checker claude` Codex
  reviews and Claude checks. With `--model` alone the reviewer is always Claude. When the chosen reviewer fails, the
  review stops and says why: it never asks another company's model to review instead. Before that choice Codex is asked for
  its account, with nothing of the change in the question: where its service takes neither the ChatGPT login nor a renewal of it, Codex is
  not chosen, neither to review nor to check, and the line that names the readers says so. An API key cannot be asked that way. Codex checks a review by Claude where it
  is installed; `--checker none` with `--backend api` (your key) or `--backend claude` (the CLI) keeps the change with
  Claude.
- The `claude` CLI runs in restricted mode (CLI 2.1.248 or later): it loads no settings file, neither yours nor the
  reviewed repository's `.claude` settings and hooks, and its file tools stay inside the folder it works in.
- `--backend claude-agent` sends the same prompt to the `claude` CLI, which may also read the repository at the
  change's head. It works in an export of that commit, with read-only tools (Read, Grep, Glob) and up to 40 turns.
  It is slower and costs more. It is meant for following callers and callees the prompt does not show.
- `--backend codex` sends the review to the `codex` CLI (`codex exec`). It has no shell: it runs no command and opens
  no file by itself. What it reads beside the question comes from read-only tools of code-intel's own: with the graph `changes`, `context`,
  `callers`, `search`, `impact` and `files`, without it `search`, `read` and `files`. No copy of the project is written, so a large one does not wait for it. The tools see what git holds in that
  commit and nothing else: a link only where it leads to another file there, a file in Git LFS as its pointer. Of changes
  that are not committed they see the files as they stand, new ones too, none that git ignores; nothing but the kept graphs (`.code-intel`, which git leaves out) is written into your
  repository. When the tools do not start, the review asks no model and ends with the reason. Each call runs in a new home folder, as the check above, so it has your
  login and the model provider you chose, and none of your rules, skills, exec-policy files or MCP servers. It starts in
  an empty folder, so the reviewed repository's own rules and skills do not steer it either. Web search, apps, plugins,
  the browser, computer use, image generation, hooks, memories, project docs, agents that codex starts by itself, the
  saved session and analytics are all off. Like the check, it needs codex 0.147 or newer. It is one model.

  With the code graph the review is one agent that searches your project. It gets what you write about the change, the diff, and the code around each place that you
  changed. The graph has your change built in already. Of each issue it says the place, one sentence, how severe it is and the lines that show it; it names no fix. The agent asks the graph for whatever it needs, as often as it wants, up to what a review may cost:

  - what the change alters in the graph (`changes`): each function, type and field that it adds, alters or takes away, who uses it now and before, who calls it by an
    interface or still says its old name, and what does not fit any more;
  - the code of a name, what is in a file, and any lines of any file, also as they were before the change (`context`);
  - who uses a thing, and who reads and sets a field (`callers`), and what a change of it reaches (`impact`);
  - a text or a pattern in any file, templates and settings too (`search`), and which files there are (`files`). A search in one folder also says where else the pattern stands.

  It looks inside of the pull request, for the case that a new line forgets, and outside of it, for code elsewhere that your change breaks, leaves undone or makes worse. Such an issue
  names the line that goes wrong. A problem of before that your change touches is an issue, too, and says that it was so before.
  What is wrong on a line that your change writes is new, also where the code had that fault before.

  It hands in each issue by itself, as soon as it has proven it. So what it found stands also when the review is ended before it is through, by the service for example. The
  review says then how it ended, calls itself `incomplete` and ends with exit 2, for nobody has read the change to its end. What does not hold after all it takes back. The lines that it asks for by their numbers code-intel gives it whole, up to 200 of a place and 1,000 characters of a line; when
  it has read what a review may cost, one more round of questions gets answers, and then it writes. After a quarter of an hour it ends.

  What you say is wanted, in the description, or in a comment, a docstring or a line of the docs that your change adds, is not among the issues, but for one of the grade high or
  without a grade, and one that the agent takes for a security hole, a secret that gets out or lost data. The agent hands it in with your words, and code-intel looks whether they stand there: else it is an issue as any
  other. It stands below the issues, under LEFT OUT, with its grade, its place, your words and where they stand (`accepted` in the JSON, with `words` and `at`), so whoever reads the review sees the
  fault and the reason side by side. With `--fail-on` what was left out still counts; where no issue in the list ends the gate, a line on stderr names it. Only the text that you give with `--description` changes that. The JSON of `python -m
  code_intel.review.one_reader` names what the agent took for a bug and dropped, each with the line that decided it.

  What your change writes again although the project has it stands apart, as a suggestion: the function that you added or made longer, the one that is much
  like it or has the same block, with file and lines of both. It comes from the graph, no model is asked, it is no issue, and `--fail-on` does not count it.
  At most five are named; none for tests, generated or vendored files, for what only moved, or for one method for each class of an interface.

  What the graph notices by itself, such as a call that no longer fits, stands in the question, and the agent says of each whether it holds. It is an issue when the agent confirms it
  by a line that is there; what got no word stands in the notes. (A change of which a model can read no file, such as one long generated file, ends at once.) Where nothing was found
  around the change, a line says that no issue was found in the code checked there, or why none was checked; the JSON says how many places were looked at (`stats.with_graph`).

  When a change includes code or settings, agent questions leave out changed tests, documentation, lockfiles, and files marked as generated.
  A move stays in scope when either name is in scope, including code moved into a test folder.
  Markdown stays in scope if it starts with `name` and `description` front matter, or shares its folder or the one above with non-test code below the repository root.
  The nearby-code rule excludes pages under `doc` and `docs`. Standard names such as README and CHANGELOG are still documentation. The front matter follows the [Agent Skills format](https://agentskills.io/specification#frontmatter).
  The review names up to five skipped files of each kind, then gives the remaining count. The JSON `unread` map lists every skipped file.
  When the retained diff has no added or deleted lines, the review uses the original diff.
  The whole change determines how many agents review it. Larger changes can get two or three agents, who divide the code and settings that remain.
  The review uses fewer agents when the remaining edits cannot be divided that many ways. Each agent gets the room of a whole review.
  Files in the same area stay together where possible. Each agent sees its part of the diff, can open the code around it, and hears which files the other parts cover.
  What two of them name on the same line is one issue, unless only one calls it older or gives it no grade.
  Each part may cost about $0.40 with gpt-6.2-sol at the standard speed, so a large change usually comes to about $1.20 at most.
  A review with very long text may cost more.

  A review with the graph reads at most 2,000 changed lines from the files in scope. Above that it asks you to split the change, reads the lines that most other
  code depends on, names the files it could not fit, and calls itself `incomplete`. It ends with exit 0. With `--fail-on` it ends with 1 for what it
  found or 2 for an incomplete review. A pure rename counts as zero textual lines. When a change exceeds the limit, files edited in place that
  only changed layout are excluded before allocating readers and counted as layout-only in the scope note.
  `[review] most_lines` in `.code-intel.toml` sets another number.

  Where the graph is not ready after 120 seconds, the review is the one without a graph, and a line says that the code around the change was not checked. Where it cannot be built, the
  same model reads the pull request with its changed files whole, and the review says that too. When no changed file is in a language that the graph reads, and with `--quick`, there is no graph and
  the change is asked about alone. Once the model is asked, it is not asked again: when it gives no answer and had handed in nothing, the review says "This change has no review" and why, names in its notes what the
  graph noticed and nobody checked, is `incomplete`, and ends with exit 2. The safety check of OpenAI, or of the service in your Codex config, can end a run in this way, also on an ordinary change: a second run can go through, and `--backend claude`
  has Claude read it. `--quick`, `--plain` and the reviews by Claude say the same. Of an answer that nobody can read, what was handed in before it stands, and the review says that there can be more.

  Without the graph, Codex opens the files itself. It walks the
  changed functions, the riskiest first and at most eight a question. For each of these it is asked to name every kind of input,
  state and order that can reach it, and then every way the change breaks it for these. The review shows all it says, the most severe first: nothing is left out, and an issue that codex calls older says "It was so before
  this change." code-intel has not looked at how well it is proven, so in the JSON each issue has `"proof": "unranked"`. A cited line of the old file is
  marked "(before)", in the JSON with `"side": "LEFT"`. A review is a sample: two runs differ.

  `--quick` shows the problems sooner. Codex is asked twice at the same time. Each walks the same functions in its head, and writes of
  each problem only the place, one sentence, how severe it is, and the one other place that decides; code-intel puts the code and the
  function's name beside them, and shows what both say of one place as one problem, with the words of both, when they agree on whether it
  is older than the change and both grade it or neither does. The problems are printed at once. How each comes about, from the input to
  the wrong result, and its fix are asked for after that, by a question without tools, and are printed below them; it also names the
  problems that are the same failure at two places. When that question fails, the problems stand and a line says so; what a gate counts
  does not change. `--format json|markdown` wait for it; the file of `--out` holds the problems before it, and all of it at the end.
  `--max-issues` counts for each of the two answers. What you edit while it runs is not part of it: all of it is about the files as they
  were when it began. On 36 changes, 30 of them known from other tests, it found about as many serious problems as the longer review without the graph,
  usually in about 60 % of the time and for about one and a half times the price: a tie, no proof that it is as good.

  An option that asks for more gives codex the facts and says how well its issues are proven, as for Claude: `--reach`,
  `--fail-on major`, `--draws 2` (asks twice) and others. This is not the agent that searches the graph. An option that only cuts, orders or prints keeps
  the agent: `--min-severity`, `--max-findings`, `--flags-last`, `--rules-off`, `--context`, also `--fail-on high|medium|low`, and any other option but `--model` at its default (for `--draws` that is 1 here, for `--checker` none). `--checker claude` has Claude check its issues. `--checker auto` does
  so too when Claude is there; without it codex checks its own issues, which is weaker, and the review says so.
  `--checker codex` is refused for a Codex review. With `--units` both are as for Claude.
- `--model` picks the model (default `claude-opus-5-5`; with `--backend codex`, `gpt-6.2-sol` where the graph is in the question and codex lists that model for your account, else `gpt-6.3-astra`,
  which think at `medium` effort; a different codex model keeps the effort that codex has for it); a review
  tells every issue that the model finds, and `--max-issues N` asks for N at most.
- With no model available, the review stops with exit 2 and the reason. It never falls back quietly to the checks.
- A long change is read whole. What a model holds decides how much of a change one question carries (about 200,000 characters
  for `gpt-6.3-astra`, 750,000 for a Claude model). A longer change is read in parts of whole files, four at a time, and a
  line on stderr says how many: each part is a call of its own, with its own price; `--max-issues` counts for each, but for the review with the graph,
  where it counts for all together. That one reads 2,000 changed lines at most, as above. Each part
  is told which files the others change, and at which definitions. Lock files, and what `.gitattributes` marks
  `linguist-generated`, come last: where there is no room beside the rest, the notes name them as not read. Any other file is
  read whole, whatever its format; where one file takes several parts, stderr names it before the model is asked. Of a single line
  that is longer than a part, as in minified code, only the beginning is read, and the notes name its file. When the model
  cannot answer for a part, the review tells what it found in the others, says `incomplete`, names the files that nobody
  read, and ends with exit 2. A change that holds only such an unread file is `not-reviewed`, never free of issues.
- A changed file the graphs lack does not stop the review. Such a file has a syntax error the Python parser drops,
  syntax newer than its grammar, or a language whose grammar is not installed. The model reads it from its diff and
  its head text, with no graph context for it, and every other file keeps its own. The review names those files and
  why: in `not_in_graph`, in `stats.not_in_graph`, and in a note on stderr before the model runs. Only an explicit
  range with no changes stops the review, with exit 2, before any model call.
- `--no-model` runs the graph checks alone, with no network; their errors and warnings are the issues.

The project's own docs (`--docs-context`, opt-in): the model also gets the passages of the repository's docs that name
what the change touches (README, guides, ADRs and design notes, changelogs) and the docstrings of the changed public
functions and classes, all read at the base, in a section after the code facts. It can then judge the change against
what the project says the code is for, its design as well as its behaviour. A doc shows intent, never a defect: an
issue that cites only docs stays minor. `--docs-root DIR` (repeatable, implies `--docs-context`) also searches a folder
of docs kept outside the repository; where it is in one, files that git ignores there are not read. The JSON's
`stats.docs_context` counts the passages found.

With `--docs-context` the answer also has DESIGN NOTES, at most 3: the design decisions the change makes. Each names
the choice, the alternative it passes over, and why the choice fits or goes against what the project says (a cited
doc passage) and does (its code). A note is grounded like an issue. It must quote the changed line that makes the
choice, on or near a changed line or inside a changed symbol, and the quote must be there. A cited id counts only
when the review listed that fact. A note that fails goes to NOTES as "design note not grounded (reason)". Notes at
one place from several draws are one decision. A decision that breaks something is reported as an issue, not a
design note. The JSON has them under `design[]` (`choice`, `alternative`, `why`, `path`, `line`, `text`, `backing`),
counted in `stats.design`.

A graph rule about the repository's own patterns (a changed function departing from what most of its siblings do) is
design context, not bug evidence. Its findings never join the facts the model reads as verified. When design notes
are asked for, the five most confident are listed apart, as the patterns the change departs from; otherwise only the
report's findings carry them.

`--plain` is the control for an evaluation: the same model, prompt and answer with no code-intel. It has no graph and
no facts, its only grounding is "is it on the diff", and what depends on the change comes from `git grep`.

### code-intel's own checks in a model review (`--flags-last`, `CODE_INTEL_REVIEW_CHECK_FACTS=1`, off by default)

A model review's issues include the findings of code-intel's own [checks](#rules). When the model raises few issues,
unproven check findings, such as new dead code or a description check, can fill the first lines of the answer, ahead
of the model's issues. Two switches change where those findings go:

- `--flags-last` runs as the review's last step, after the cross-check. It ranks every unproven check finding after
  every model issue, and keeps at most one of them among the ranked issues. The rest are listed apart and never
  ranked: `graph_flags` in the JSON, "CODE-INTEL FLAGS" in text, and "**Code-intel flags**" in markdown. A finding
  that code-intel proved (a blocker with its proof) keeps its place.
- `CODE_INTEL_REVIEW_CHECK_FACTS=1` also makes each check finding anchored on a line the change added or removed (side
  `LEFT`, a base line) a `check` fact. The fact sits in the evidence block right after the proofs, with its line's
  code. A removed line's code comes from the base, with the base's line number, because the head's numbers name
  other code. A finding from a proven rule is a proof. The review JSON also lists each such finding in
  `check_issues`, whether or not it ranked among the issues. `stats.check_facts` counts the facts, the checks on
  changed lines, and all checks. A check off the changed lines is not a fact. Without the variable, every output is
  as before.

Both are off by default because neither is measured yet: nobody knows whether moving check findings out of the
ranked issues, or showing them to the model as facts, catches more real bugs or only adds wrong comments.

**What it costs.** The last line is the estimated price of every model call of the review, a second answer, a retry and the check by
another model too, at the maker's API price: `Estimated API price: 0.43 to 0.49 dollars (141,000 tokens in, 110,000 of them cached, 3,400
out)`. It is there also when you use a login on a plan, where these calls have no bill of their own. Two numbers stand there
where codex did not say how much of the input went into a cache: OpenAI bills that higher. "Not known" stands there when a
call did not say what it took, or when the model, or the speed at which it was asked, is not in code-intel's price list (`code_intel/review/prices.toml`, each
price with its source and date). At a quicker speed than the standard one the line names it (`1.10 dollars, gpt-6.2-sol at the fast speed`) and has its price. When its
fast service is too full OpenAI may answer at the standard speed and bill that; Codex does not say so, and then the bill is lower than this line. A price for a region, a discount or a single request above 272,000 tokens is not in it. In
the JSON: `stats.api_price`, and call by call `stats.model_calls`.

## Unit review (`--units`)

`--units` adds a review of one changed unit at a time to the review of the whole change. A reply that has to weigh
dozens of places at once skims them; one unit alone, with one generic question set, gets read. The units' claims join
the whole-change drafts, each place once (as in step 3), and go through
the same grounding and cross-check. The unit calls run while the whole-change draws do, so the review waits for the
longer of the two, not for both one after the other. `--units-only` reviews the units alone. Where they leave something
out (a file in another language, a configuration, units past the 40th, the end of a changed line over 240 characters),
the model is asked about the whole change meanwhile, and a note says so: one more question for each draw, two by
default, and more for a change that is read in parts. What it finds joins the units' findings, and each is checked by
itself. Where both found something, the checker is then asked once which of them are the same bug, and those are one
issue, in the words of both; without a checker each stands. When every unit, or the question about the whole change, gets
no answer, what the other found stands and the review is `incomplete`. Python tests, prose (`.md`, `.rst`, `.adoc`) and
lock files beside units ask nothing more. code-intel cuts
the change into units from the diff and the syntax trees of both sides, never from the graph, so the units are the
same with or without one:

- a changed function or method (a def nested in it folds into it);
- a removed function or method, at its base lines;
- a class body's changed lines outside its methods (its header and fields);
- per file, the changed lines outside every def (module code).

The changes that make no unit are listed with the reason: comment, blank-line, docstring or whitespace-only changes;
tests (they appear as the tests of the units they reach); non-Python files; generated files. A file whose old or new
side does not parse is one module unit.

Each unit shows its diff (both sides; a removed line carries its base number, `b12`) and its whole new body, numbered.
With the graph, these follow in this order while they fit the unit's 6,000 tokens: the other changed units one call
away, its callers (outside the change first: the call line and the three lines after it, which show how the result is
used), its callees, and the tests that reach it, by id. At most 8 callers, 8 callees and 5 tests are shown. A body
over 3,000 tokens keeps its signature, each changed line with 20 lines around it, and its return and raise lines.
What the budget or a cap leaves out is named in the unit ("callers: 3 of 9 shown"). A module unit has no graph
items. A change with more than 40 units has its largest ones reviewed one by one; the rest are recorded as cut, and are
read with the whole change.

The model answers each unit once per draw, with one question set: does the change break what a caller expects, an
error path, state or data consistency, or concurrency, or leave something that should have changed with it? It gives
the lines as evidence. A reply with no answer is asked once more, and a call that fails is made once more after 10
seconds; a unit still without an answer is left out and listed (`stats.units_failed`), never read as "no issues". When
every unit fails and nothing else was asked, `--units-only` stops with exit 2, since nothing was reviewed; with `--units` the whole-change review
stands alone and a note says so. The claims are grounded and deduplicated like any model review's.

With `--units-only`, each finding then gets one verify call, by the other model family: is it wrong at this commit?
(`--checker none` skips the call, and so does a missing second family; the report's `unchecked` says which.) A finding
is dropped only on a "yes" whose proof quotes code the checker was shown: a whole shown line, or at least 8 characters
of one. A "yes" without such a quote keeps the finding, marked, and so does a verify call that fails ("unsure"). A
kept finding the checker says the base already had becomes pre-existing (a blocker stays a blocker). code-intel's own
findings are never put to the checker. Unit calls and verify calls run up to 6 at once, and their results are read in
unit and finding order, so the answer is the one that calls made one at a time would give. The report's `stats` record
what each unit and each verify call did.

```
$ code-intel review main...HEAD --units
$ code-intel review main...HEAD --units --dump-units
$ code-intel review main...HEAD --units --no-graph-context
```

`--dump-units` prints the units as JSON (the spans each shows, its tokens, what its budget cut) and the skipped
changes, and calls no model. `--no-graph-context` makes each unit its diff and body alone and builds no graph: it is
the measurement control (does the split help, or the graph?), not a mode to use. Nothing else is asked with it, so where
the units leave something out it says `incomplete` and ends with exit 2. `--units` does not combine with
`--plain`, `--graph-tools` or `--prompt-file`: unit review has its own prompt, and `--no-graph-context` is its
no-graph control.

## Checking another reviewer's findings (`--verify`)

`code-intel review BASE...HEAD --verify findings.json` reads any reviewer's JSON: a list, or the list under a key
such as `findings`, `issues` or `comments`. It runs the same last two stages on those findings, instead of reviewing:

1. **Grounding.** A finding the graph contradicts is dropped, with the reason.
2. **The other family's check.** Each finding grounding kept goes to the model family that did NOT write it:
   - Codex checks a Claude finding, and Claude (`--model`) checks a Codex or GPT one;
   - the family is read from the finding's `family`, `reviewer`, `model` or `arm` field;
   - a finding that names no family is checked by Codex.

   Each checking model gets its findings in one call, with the same material as the review's own check (step 4
   above): code-intel's facts about the change, the code around each finding's place at the base and the head, the
   code behind any code-intel fact id the finding quotes (`[caller:path:line]`), the call sites of its function, and
   the diff.

   Nothing is dropped at this stage. Each finding is flagged: `disputed` (a no quoting shown code), `pre_existing` (the
   base already had it) or `unreachable` (no listed call site passes its input, where the graph knows every caller).
   Kept findings keep the reviewer's order, except that disputed and unreachable ones move after the others.

`--checker codex` or `--checker claude` sends every finding to that model. `--checker none` or `--no-model` stops
after grounding. Before a model is asked, a line on stderr names each one that gets the change and its company. The JSON lists `kept` and `dropped`, each finding whole with its `verify` reason and its `check`
(`verdict`, `by`, `proof`, `severity`, `new`, `reachable`). Its `counts` cover each stage: findings, grounded, rejected
(disputed), unverified, pre_existing, unreachable, kept, dropped. A
union of two families' findings can be passed as one file, and each side is then checked by the other family.

## Rules

| Rule | Catches | Graph facts used |
|------|---------|------------------|
| `broken-call` | a call that no longer binds to the signature it calls (missing, extra or unknown arguments; constructors too). In Go: a call that the new signature of a function or method surely refuses, by the number of values and results and by their types; a constant takes the type that is asked for, and where the text alone cannot say, as whether a type has the methods that an interface asks for, nothing is told | CALLS edges with call lines, stored parameter lists, Python's binding rules; in Go the source of both sides and the language's rules for assigning a value |
| `removed-still-referenced` | a removed, renamed or moved symbol that imports, calls or subclasses still use; a constant or a variable that a Python file or a Go package has no more; a constant that a TypeScript or JavaScript file has no more, where the file is still there and the names in the code show that nothing gives it to its user; a name that a Python, TypeScript or JavaScript file only passed on, by an import, and that others still take from there | base-graph references mapped through the exact diff line map, re-checked against the head graph |
| `member-became-value` | a property or method replaced by a field of the same name in Python, TypeScript or JavaScript | keeps a removal check's call error only for a plain literal whose class has no other base or write of the name. Remaining uses are listed in one warning at the field, and a method that overrode a base method gets a warning that names the base method |
| `contract-change` | a changed function's contract, checked where each caller uses it, in any file: it now returns None on a path (a caller uses the result with no None check), it became a generator (a caller indexes it, takes its `len` or tests its truth), or a returned dict lost a key (a caller reads it). A warning when a call site is at risk, info listing the callers otherwise; no finding when nothing calls it | CALLS edges with call lines; Python's `ast` of the function at both sides and of each caller |
| `public-api-break` | a public symbol removed or changed incompatibly (lost default, new required parameter, reordered parameters). In Go: a function, type, constant or variable that is gone from its package, and a field or method that a value of a type no longer has, also one that came from an embedded type; one comment per type, group of constants or file that moved, with the systems where not every build loses it; and one that stays and is something else: other arguments or results, a field or variable of another type, a type made of another one, an interface that asks for more methods. It is a warning where an ordinary use stops compiling, and info where only code that takes a function for a value does (one more argument that a call may leave out) | dead-code public-API and `__all__` roots; in Go the source of both sides, and the highest release of the module from v1 on that is no later than the change, by its tags on any branch; of a module with a program, which nowhere offers itself as a library (no text or comment that says how to fetch or import it, no link to its page on pkg.go.dev, no example that imports it), only the packages that its texts or examples show by their import path |
| `override-drift` | a method whose signature changed while its overrides or base did not; an override renamed or removed so that it silently stops overriding | EXTENDS chains, external bases |
| `untested-hub-change` | a symbol in the top decile of fan-in changed and code-intel's [test selection](tests-for.md) finds no test for it. A note, not a warning: a test can still run code in ways no static link shows (a CLI runner, dynamic dispatch) | the test selection: call paths, fixtures, class heritage, imports, test names |
| `logic-flip` | an inverted condition (`not`, `==`/`!=`, `<`/`>=`, `and`/`or`) in a function with callers, with no test change | diff hunks, fan-in, tests |
| `undoes-recent-fix` | lines the change rewrites or removes were last written by a code fix (its subject says fix, bug, crash, regression...; not docs, tests, lint or typing) less than a year before the change. The comment names the fix commit with its subject, and its tests. In a shallow clone, the lines that git gives to a commit where the clone's history starts are not checked, for they may be older; a note says how many of those it looked at | `git blame` of the base side past formatting commits (the `description-why` blame), commit dates |
| `readds-fixed-code` | lines the change adds were taken out earlier by a code fix (the same fix test as `undoes-recent-fix`; a revert is never a fix), so the fixed bug can come back. One comment per fix and file, at most three; each names the fix commit, its age, the issues its subject cites and the tests it changed. Docs, tests, style sheets, lock files and binaries are skipped | `git log -S` at the base for the most distinctive added lines (at most 12 searches and 30 s per review), the line's count before and after each commit |
| `test-regression` | A selected test passed at the base and failed at the head (error), or a new test failed (warning). The finding quotes the failure and names the changed symbol. | [Opt-in pytest runs](#running-selected-tests) |
| `field-contract` | a field of a data model (dataclass, pydantic, attrs, TypedDict, NamedTuple, Enum) removed, renamed or retyped, and the code in other files that still uses it: `Model(f=…)`, `Model.F`, `x.f` on a variable typed as the model (certain), or `.f` / `["f"]` by a name nothing else in the repository binds (a warning alone). One finding per model, naming each changed field; a retyped field counts only uses the change left as they were, and a new spelling of the same type (`Optional[X]` / `X \| None`, `List` / `list`, `list` / `list[Any]`) is no retype | both sides' class bodies, base classes followed through the repository, files with IMPORTS, CALLS, USES_TYPE or EXTENDS edges to the class or its module |
| `required-field` | a data model (dataclass, attrs, pydantic, NamedTuple) that now requires a field (added without a default, or its default taken away), and each call that builds it, a subclass, or `cls(…)` in its own factories, passing every required parameter before the change and not after (by keyword or by position). Calls with `*args` / `**kwargs` and classes with their own `__init__` are left out. For a Django model, a warning instead: a new NOT NULL column with no default, when the app keeps migrations and the change adds none naming it | both sides' `__init__` parameters (base model fields first), EXTENDS edges for subclasses, files referencing the class or its module, the app's `migrations` folder |
| `new-dead-code` | new unreachable code, or code that loses reachability when this change removes a caller. If callers remain, names them and links to their call sites | dead-code analysis on both sides |
| `design-drift` | a note: an added or modified function leaves out (or, modified, drops) a practice that at least 2 and two thirds of its siblings share: what they catch and raise, how they log, the context managers they enter (sessions, transactions, locks), an early input check, configuration access, async, a retry decorator, a shared call. Siblings are unchanged, non-test functions doing the same kind of job: the same method in classes sharing a base, the same registration decorator, two or more shared rarely-called callees, or the same leading name word and parameters. Each practice cites two sibling sites | EXTENDS chains, decorators, CALLS edges, parameter names, the siblings' bodies (`code_intel/review/drift.py`) |
| `unchecked-none` | a function the change newly calls (or calls on a line it added) returns None on some path and a value on others, and a line the change added uses the result as an object (`x.attr`, `x[...]`, `f(...).attr`) with no check of it in between; `x = f() or default` never counts. The evidence is the callee's own `return None` line, outside the diff | CALLS edges at both sides, the callee's body at the head (`code_intel/review/contracts.py`) |
| `framework-rule` | an added line that breaks a rule its framework's own documentation states, only in a repository that imports that framework and is not it, never in a test file: a clock, random or new-id call in Temporal workflow code; a FastAPI `on_event` handler (a lifespan replaces it) or a yield dependency whose cleanup is outside `finally`; a Celery task sent inside a Django transaction block or before the sending function's own commit; an API of the other pydantic major than the one the dependency files declare; a SQLAlchemy session never closed, returned or handed on. Each finding cites the documentation page | the head graph's external modules, the file's imports, the added lines (`code_intel/review/rulepacks.py`; the rules are data in `code_intel/review/libraries.py`, admitted by [decision 0141](decisions/0141-framework-rule-packs.md)) |

Severity says what happens if the change merges as it is. **error**: it fails at import or call time. **warning**:
behaviour changes for callers, or a public API breaks. **info**: a note (suspected dead code, an override renamed
together with its base). Signature checks cover Python; the reference and dead-code checks work for every indexed
language.

## Where the findings show up

- **`code-intel review`**: the issues, worst first, as [above](#the-model-review-the-default). With `--no-model` these are the findings
  of the checks.
- **Pull-request comment** (`code-intel pr`, `code-intel prepush --markdown`): a "Graph checks" table (errors and
  warnings) above the dependency sections. A removed definition the checks already report is not listed twice.
- **Terminal** (`code-intel prepush`): the findings first, then the dependency tables.
- **JSON**: `code-intel review --format json` is the full report (`findings[]`, `changed_symbols[]`, `units[]`,
  `tests_to_run`, `stats`). In a review by Codex the checks run for it and for the file of `--out` alone, beside the model, and it waits for them; the text and the markdown show nothing of them, so there they do not run. Where there is no graph, as with `--quick` and `--plain`, or a check or the agent's program breaks off, these lists and the verdict in `summary` (but for `incomplete`) are absent: then it is not known what the checks would find, and a note says so. An empty list means that the checks found nothing. `notes` names what they left out or could not compare, and `not_in_graph` a changed file that the graph lacks. `code-intel pr --json` / `prepush --json` add `findings[]`, `checks` (schema, verdict,
  counts, `tests_to_run`, seconds) and `counts.check_errors` / `counts.check_warnings` to the diff report. Each
  finding has a stable `id`, `rule`, `severity`, `confidence`, an anchor `path:line` on the changed side when one
  exists, `evidence[]` (with `path:line`, the code on the line, the graph fact and whether the site is in the diff),
  `suggestion` and `tests`.
- **Gate**: `--fail-on error` (or `warning`) exits 1 when a finding has that severity or worse, so a pre-push hook
  or CI job can stop a change that breaks its callers.

If the checks cannot run (a tree git cannot read, say), the report says so in `checks.error` and is otherwise
unchanged.

### Placing an issue on its change (`CODE_INTEL_REVIEW_ANCHOR=1`, off by default)

A model often states a bug where it bites (a caller, a later use) rather than at the change that introduces it, so
a reader of the diff misses it. With `CODE_INTEL_REVIEW_ANCHOR=1` (exactly `1`), the review's built-in prompt asks
for the changed line, inside a diff hunk, that introduces each issue, and apart from it, where the issue bites
(`bites_at`). A prompt given with `--prompt-file` is unchanged. The review does not show `bites_at`, and it never
moves an issue itself.

A model-free step re-places issues already stored:

```bash
PYTHON -P -m code_intel.review.anchor REPO BASE HEAD DRAFTS.json OUT.json
```

`PYTHON` is the one that code-intel is installed in: the `command` that `code-intel setup` writes into `.mcp.json`.

The input holds objects with `path` and `line`. In a `code-intel review --format json` output, the step places
`issues`, the review's answer. The output's `findings` (code-intel's own graph findings) and `pre_existing` stay as
they are. Any other file has its `findings` list placed (another reviewer's findings), or is a bare list, placed
whole. Every other key is kept.

An issue stays where it is when it has no line, lies within 3 lines of a changed hunk or of a removed line, or is on
the base side (`side` LEFT). Otherwise it moves to the nearest changed line of the innermost changed Python function
that holds its line. Failing that, an issue in a Python file moves to the first changed line of the one changed
function it names in code form: its `symbol`, a call `name(`, a dotted `x.name`, or a backticked name. A name in
plain prose does not count. Otherwise it stays. A moved issue gets `bites_at` (its old place), `anchored` (`from`,
`rule`, `function`) and "(bites at path:line)" in its text. The step reads only git. It prints which list it placed
(`list`) and how many issues moved, by which rule, and a second run changes nothing.

It is off by default because it is not measured yet: nobody knows whether placing issues on the change helps a
reader, or a judge, find the bug.

## Description vs diff

A reviewer reads the description first and the diff through it, so a wrong description does harm. "Refactor, no
behaviour change" makes a reviewer skim a diff that may break nine callers. The checks read the claims in the
description and check each one against the diff and both graphs:

| Rule | Fires when |
|------|------------|
| `description-contradiction` | the description says "no behaviour change", "refactor", "non-breaking" or "does not change X", and the graph checks say otherwise (error when a call now fails) |
| `description-unclaimed-change` | a change with callers outside the diff, public reach or hub fan-in is never named, by symbol, class, file or module (a warning when that change also has a graph finding) |
| `description-claim-unmet` | "rename A to B", or a sentence in which the change removes `X` ("Remove `X`", "This change drops `X`"), and the diff does not do it |
| `description-tests` | "adds tests" with no test file in the diff; a named test that does not exist, or that reaches none of the changed code |
| `description-why` | lines this change removes came with a commit that gives a reason (a fix, a workaround, `#123`), and the description names neither the commit nor its issue. The comment names the commit and its subject. It quotes no other sentence of the message, for nothing there says which lines a sentence is about. The lines come from `git blame` on the base, and the commit message is read as [`code-intel why`](why.md) reads it: issue references, sentences that state a reason, and formatter or typo commits skipped. Blame looks past a commit that only reformats, and past the shas in `.git-blame-ignore-revs`, to the commit that wrote the line; the evidence names the formatting commits it looked past |

A finding quotes the claim it checks. The graph checks use patterns and ignore fenced code, HTML comments
and quoted replies. A `refactor:` title counts as a weaker claim about behaviour.

When a description mentions changing only documentation or only tests, the review model checks what the
author says about the whole patch. A `docs:` or `test:` prefix alone makes no such promise. A warning quotes
the description and cites an added or removed line of code outside the stated scope. A test assertion counts
as code for a claim about documentation. Reviews without a model skip these two scope checks.

The coverage side is lenient on purpose: any word
of the text that equals a symbol's name, its class or its file stem counts as naming it.

Where the description comes from:
- `code-intel pr`: the pull request's title and body, from the GitHub event; without an event, the commit messages
  of the range.
- `code-intel prepush --description FILE`, or, with `--committed`, the commit messages of the branch.
- `code-intel review --description FILE` (or `-` for stdin): these checks run where the review uses the graph, and the errors and warnings
  stand under "The description and the change do not agree". A text that the review finds by itself is not checked. In every review by a
  model the text also decides what is left out
  ([above](#the-model-review-the-default)).
- Uncommitted work has no description, so plain `code-intel review` and `code-intel prepush` skip these checks.

The JSON report lists the claims it read under `description`.

## The repository's own rules

Maintainers write their review policy down: `AGENTS.md`, `CLAUDE.md`, `rule.md` / `rules.md`, `.cursorrules`,
`.cursor/rules/`, `rules/*.md`, `CONTRIBUTING`, `.github/copilot-instructions.md`, `.github/instructions/` and the
pull-request template. `code_intel.qa.rules.rule_files` reads them from the **base** side of the change (a change
cannot rewrite the rules it is judged by), straight from git. Each file comes with its sha256, so a reviewer run can
record exactly which rules it was given.

Most of that text needs a reader. Three requirements are common and can be checked against the diff, and
`code-intel review --rules` notes the ones a code change does not meet, in one `repo-rule-unmet` note (info) that
quotes the sentence and file that ask for it:

| Requirement | The rules say, for example | Not met when |
|---|---|---|
| tests | "Add tests that fail without the change" | the change edits code and adds or changes no test file |
| changelog | "Add an entry in CHANGES.rst" | the change edits code and no changelog or news file |
| versionchanged | "Add `.. versionchanged::` entries" | a public function is added or its parameters change, and no added line says `versionadded` / `versionchanged` |

It is a note on process, not a bug finding, so it is off by default.

## Review with agents

`code-intel setup --review` installs two review skills and five read-only reviewer agents into the repository's
`.claude/` folder, next to what `code-intel setup` writes. The skills are:
- `code-intel-review` runs the reviewers below over `code-intel review`'s report;
- `review-with-code-intel` is one agent reviewing in a loop over code-intel's MCP tools. It starts from the change and
  the code a level or two around it, then tries to break the change: invariants and every reader and writer of the
  state, moved logic that no longer behaves the same, ordering and retries, partial failure, caches, existing data, a
  past fix undone. Each hypothesis is decided by the query that could disprove it, and each claim cites a `path:line`
  the graph returned.

When `review-with-code-intel` is invoked, it runs two commands before the model reads anything, so a review never
starts without code-intel's answer ([decision 0145](decisions/0145-the-review-skill-runs-code-intels-review-context-when-it-loads.md),
[decision 0146](decisions/0146-the-review-skill-asks-the-model-to-answer-each-of-code-intels-findings.md)):
- `code-intel review-context`, for the range in `CODE_INTEL_REVIEW_RANGE` (all that a pull request of the branch would hold when it is
  unset): every flag code-intel raises, with its proof and code;
- `code-intel review-findings`: when `CODE_INTEL_REVIEW_FINDINGS` names a stored `code-intel review --format json`
  output, its issues numbered F1, F2, ... ("none given" otherwise). The model answers each one with a CONFIRMED or a
  REFUTED line that cites the code, and a confirmed one goes into its report.

The answer opens with `code-intel context: ...` and `code-intel findings: ...` (`MISSING` when either is absent), so a
reader or a harness can tell a review that had code-intel's answer from one that did not. The commands need
`code-intel` on the agent's PATH, and one that fails stops the skill rather than letting the review go on without it.

```bash
export CODE_INTEL_REVIEW_RANGE=main...HEAD
code-intel review main...HEAD --format json > review.json
export CODE_INTEL_REVIEW_FINDINGS=review.json
code-intel review-findings --format json
```

The first line names the change that the skill's commands review. The next two are optional: they give the model code-intel's own findings
to check. The last prints the same numbered list for a harness.

`code-intel setup --review` also registers the server with every tool served (`CODE_INTEL_TOOLS=all`, see
[decision 0143](decisions/0143-setup-review-serves-the-tools-the-pack-calls.md)): the skills and agents call `why`,
`coupling`, `tests_for`, `detect_changes` and `diff_impact`, which the default core set leaves out. `--tools` names
another set. A later `code-intel setup` without `--review` or `--tools` registers the default again.

Without the pack, the server's instructions hold the same loop as a short rule whenever `impact` is served, and `code-intel rules` prints it.

Every reviewer starts from the graph facts instead of grepping:
- `review-area` reviews one group of changed symbols that call each other, in depth;
- `review-lens` looks across the whole change through one lens: consumers, contracts, state, failure or tests;
- `review-owner` reviews as the maintainers would, and reads `code-intel why` for the reasons a changed hub or
  public symbol is the way it is;
- `review-premortem` writes the three most likely incidents after merge;
- `review-crosscheck` verifies every finding against the code before it is reported.

| Command | What it does |
|---|---|
| `code-intel setup --review` | installs or updates the pack; files without the pack's marker are never touched |
| `code-intel setup --review --dry-run` | shows what would change |
| `code-intel setup --review --remove` | removes the pack's files |
| `code-intel review main...HEAD --context` | prints the packet the reviewers read: per changed symbol, the signature before and after, callers (marked outside the diff), tests, the contracts of the functions it newly calls, and the hunk |

`--llm` adds an older, narrower model pass to the graph checks; evaluation runs use it as one of their arms. It looks
for what the graph cannot see, such as a wrong value, a swapped argument of the same type, or a branch that now does
the wrong thing:

With [uv](https://docs.astral.sh/uv/getting-started/installation/). `--force` replaces the installation, so name every optional part that you
want in one command. For another installation, use the command that code-intel prints when you ask for this. Set `ANTHROPIC_API_KEY`, too.

```bash
uv tool install --force --python 3.13 "code-intel[synthesis] @ git+https://github.com/anantduggal/code-intel"
code-intel review main...HEAD --llm
```

The model gets the diff, the graph findings and the graph context. Each model finding is kept only when its
`path:line` is in changed code, inside a changed symbol, or on a site the graph cited. Kept findings have rule `llm`
and a lower confidence than firm graph evidence. Without the extra or the key, the review still runs and prints a
warning that says why the model pass did not run. When the model's answer was cut off or cannot be read, the review ends with 2.

### What the changed lines rely on (`--peers`, off by default)

The call graph gives a change's callers and callees, but not what a called function promises, how the rest of the
code uses it, or which other code fills or reads the data the change touches. `--peers` shows those facts outside
the diff, in three parts, each ranked and capped:
- **contracts**: for each function or class of the repository that a changed line calls (one the change also
  changes is left out, since its code is in the diff), its signature, the first line of its docstring, its raise
  and assert lines (a raise with its guarding `if`), the returns a caller may not expect (`None`, or a constant or
  empty value from a function that returns a value elsewhere), and whether it can fall off its end;
- **siblings**: up to three other calls of each, with the lines that use the result, code before tests;
- **fields**: the other code that reads, writes or declares the attributes, string keys, record keywords and class
  fields the changed lines read or write. Method calls, dunders and the attributes of modules from outside the
  repository are left out. A name with more than 40 other places is named, not listed.

In a whole-change review the block comes ahead of the reach context's code, and with `--reach` it is also the JSON's
`peers` key, for a harness that adds it to another prompt. With `--units`, each unit gets the rows for its own
changed lines, which also go into its verify call's evidence. A unit prompt that cannot show a part is recorded in
`stats.unit_parts_not_shown`.

It is off by default because it is not measured yet: an A/B on real pull requests has to show whether it catches
more real bugs without adding wrong comments. `--no-peers`, the default, leaves the prompts exactly as they are
without it.

### Facts a model review cites

The JSON report's `facts[]` lists, for each changed symbol, the places a reviewer should open, and gives each one an
id the review can cite:
- `caller:path:line`: a call site, to depth 2, outside test code. Depth 1 comes before depth 2, and sites outside the
  diff come first; the 15 nearest are listed per symbol;
- `test:<test id>`: a test code-intel's selection finds (the 5 closest);
- `result:path::name`: when running selected tests, a changed function that returned something else on an input the tests gave
  it at both sides;
- `callee:path:line`: a function a changed symbol calls, to depth 2, at its definition;
- `doc:path:line`, only with `--docs-context`: a passage of the project's own docs that names a changed symbol, or the docstring of
  a changed public function or class, read at the base (what the project said before the change). It is the intent
  a design is judged against. In a prompt, docs follow the code in a section of their own, so they never take a
  caller's place.

`proof` is true only where code-intel proved it: a call that no longer binds, or a test that passed at the base and
fails (or cannot import) at the head. In both modes the head runs first. On a repository of more than 5,000
tracked files where no selected test runs at the head, the base is skipped, and a note starting `TESTS DID NOT RUN`
quotes the error. See [ADR 0097](decisions/0097-review-facts-a-model-cites.md).

### Running selected tests

Reviews skip pytest by default. Both options run selected tests in fresh copies of the head and base.
The head can include your uncommitted changes. Ignored extras and Git metadata stay out of the copy.
Python processes started by tests inherit the copy's `src` directory on `PYTHONPATH`, or its root if there is no `src`.
If function traces reach their output limit, the review says so and keeps the test outcomes. It compares return
values only for cases with complete traces on both sides.

**`--run-tests` has changed.** It now requires a local Docker worker. For a trusted local Linux image containing
Python, pytest and the project's dependencies, supply the full base commit and immutable [image ID](https://docs.docker.com/reference/cli/docker/image/inspect/).
For example, use your own local image name in place of `my-tests` when reviewing uncommitted changes.

```sh
base=$(git rev-parse HEAD)
image=$(docker image inspect --format '{{.Id}}' my-tests)
code-intel review --run-tests --test-image "$base@$image"
```

Use Docker Desktop on macOS or a local Docker Engine with the system socket on Linux. Both revisions use the same
image. Each run has a private home and scratch directory, no host mounts and no external network. The review never
pulls an image or installs dependencies. If the image, files, required isolation or pytest run is unavailable, the
review continues with a reason in its notes. There is no automatic retry on the host.

**`--run-tests-here` runs code on your machine. Use it only for changes you trust.** A separate copy and a clean
environment keep ordinary test writes out of the checkout. The test can still access your files, network and
credentials. The CLI prints a warning before review starts. The Action and MCP do not offer this option.

```sh
code-intel review --run-tests-here --test-python .venv/bin/python --test-env APP_MODE
```

The interpreter defaults to the one running code-intel. Use `--test-env NAME` once per additional variable that
the tests need. Only pass variables you want the change to read. The runner manages its own home, temporary directory
and Python settings. Both options above for the interpreter and environment require `--run-tests-here`.

### Installed packages' contracts (`--package-contracts`, off by default)

A change that calls a function of an installed package relies on that function's contract, and the contract is not in
the repository. `--package-contracts` reads it from the repository's own site-packages. For each call on a line the
change added, it finds the callee named through the file's own imports and shows its signature, the first lines of
its docstring, its raise and assert lines (each raise with the `if` that guards it), a `None` it can return, and a
deprecation. A class called is shown by its `__init__`. The source is parsed, never imported or run; the repository's
own modules and the standard library are left out.

With `--units`, each unit gets the contracts of its own calls (at most 8 functions, about 600 tokens).
`--reach-sections contracts` puts the whole change's contracts, about 1,500 tokens at most, ahead of the reach
context's code. The site-packages folder comes from `--site-packages DIR` (repeatable), else
`CODE_INTEL_SITE_PACKAGES`, else the repository's `.venv`, `venv` or `env`. When none is found the contracts are left
out and `stats.package_contracts` says why. A unit prompt that cannot show them is recorded in
`stats.unit_parts_not_shown`, so a run meant to show them never passes for one without them.

It is off by default because it is not measured yet: nobody knows whether showing these contracts catches more real
bugs or only adds wrong comments.

### Review skills (`--skills`)

With `--skills`, the model also gets short checklists, and only for the kinds of code the change touches. A **review
skill** is a file in `code_intel/review/skills/`. Its frontmatter names its triggers, the views it reads, and the
per-class checklist it replaces; its body holds at most six checks. A trigger is data over:
- the **tags** of a changed symbol, read at review time from the two snapshots;
- the changed files;
- the graph rules that fired.

It never names a repository, a file or a symbol. A symbol fires only where its own lines changed, so editing a method
of a data model does not load the model's field checks. `added_any` and `removed_any` read the tags of the changed
lines themselves, so an unrelated edit inside a function that already awaits does not load the async checks.

| Tag | On a symbol that |
|---|---|
| `async`, `awaits` | is `async def`; awaits, or uses `async with` / `async for` |
| `async-caller` | is called from an `async def` |
| `data-model` | is a class with a model base (followed through the project's own bases) or a model decorator |
| `config-reader` | reads env, settings or config keys |
| `db`, `http-client` | calls an ORM, a session or SQL; opens an HTTP connection (`urlopen`, a `ClientSession`) |
| `handler` | has a route, task or consumer decorator |
| `exception-boundary`, `raises` | catches `Exception` or everything; raises |
| `public-api`, `hub`, `test` | is public API; has the repo's top-decile fan-in; is test code |

Skills shipped:

| Skill | Fires on | Replaces |
|---|---|---|
| `async-contract` | `async` added or removed; an added line that awaits; the `async-contract` rule | async |
| `model-fields` | a data model's own lines (fields, defaults, bases, decorators); the `field-contract` and `required-field` rules | data-model fields |
| `config-keys` | an added or removed line that reads config, in a function or at module level; a changed config file; the `config-key` rule | configuration |

The router (`code_intel/review/router.py`) decides what loads. It picks a tier from the change's features:
- **T0:** a docs-, tests- or generated-only change, or one with no changed line. One draw and no skills.
- **T2:** a public or hub symbol called from outside the diff, or a graph finding at error severity. The checker is
  required.
- **T1:** every other change.

Each part (a second draw, the checker, each skill or checklist) has a value, from the cost ledger or else a prior,
and an estimated cost. Under a dollar or time budget, the least value per cost is dropped first. A part the ledger
shows does not pay is dropped even with no budget. Its plan record (`code-intel.review-plan/1`) is the JSON
report's `stats.plan`. For now `--skills` applies only the plan's skills and checklists; the draws and checker it
suggests are recorded, not applied.

Under its checks, a skill's block lists what it reads about the symbols it fired on, each line under the view's name:
- `[callers]`: each call site, by the evidence block's fact id (`[caller:path:line]`), and whether the function it
  sits in is async;
- `[contract]`: the function's contract at base and at head: async, what it returns, whether it may return None,
  what it raises.

Views are made from the review's own facts, and one fact is cited once per run. A skill may read only a view this
build renders. A skill that names any other view, or a check that names a view its skill does not read, fails at load.
Where a graph rule already lists the sites, the check points at that finding instead of a view: `field-contract`
lists a changed field's uses, and `config-key` lists where a key is defined, set or read.

An agent reviewing a change can ask for the same skills one step at a time: `review_skills(ref)` names the skills
that fire, where and why; `review_skill(name)` gives one skill's checks; `review_view(ref, node, view)` gives one
view. They are opt-in MCP tools: `CODE_INTEL_TOOLS=core,review_skills,review_skill,review_view`.

Kinds no skill replaces yet (database access, exception handling, public API) load as the per-class checklists,
seen in the change's own lines. The JSON report's `stats.plan` records each skill that loaded, where it fired, the
trigger that fired it, and its size. A malformed skill (an unknown tag, predicate, view or checklist kind) fails
when the catalog loads, never mid-review. See [ADR 0098](decisions/0098-review-skills-fire-on-graph-tags.md).

## How well it works

`eval/review/` measures the checks on public repositories in two ways:
- it seeds one known breaking edit at a time into a real commit (a signature change, a deleted function, a rename,
  an inverted condition, an unreachable helper) and counts how many the checks catch;
- it counts the false alarms on the last 30 merged commits.

`eval/review/describe_bench.py` checks the same seeded edits against an honest description, a lying one ("no
behaviour change") and one that omits the edit, and checks the last merged commits against their own messages.
The method and commands are in `eval/review/README.md`.

## Why it works this way

- [0030](decisions/0030-review-on-two-snapshots.md): the review compares two in-memory snapshots through an exact
  line map, and binds calls with the language's rules instead of counting arguments.
- [0031](decisions/0031-description-claims-by-pattern.md): the description is read with patterns, strict on
  contradictions and lenient on omissions.
- [0032](decisions/0032-model-findings-kept-where-the-graph-can-place-them.md): a model's finding is kept only
  where the graph can place it.
