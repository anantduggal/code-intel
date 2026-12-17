# 0095. Agent skills with an always-loaded index, and `sites` for graph ∪ grep

**Status:** Proposed.

## Context

In our agent A/B runs on hand-written DEV tasks (Sonnet 5.5, two seeds), the agent with `code-intel setup` used the
graph on 95 % of impact tasks, yet scored 0.08 F1 below the agent with grep alone (0.84 vs 0.93). In every losing run
the agent copied the graph's caller list as complete. The graph had missed a call inside a nested function, or a call
through an untyped receiver, and the agent did not check its list against a text search. Rules in CLAUDE.md made the
agent use the tool. They did not make it use the tool correctly.

Competing code-graph tools leave the job of reconciling the graph with grep to the model. Several tell it not to grep
at all.

## Decision

Ship a skill pack and the command it relies on.

- `code-intel sites SYMBOL` joins the graph's dependent edges into the symbol, and into every symbol of the same name,
  with a whole-word search of the files. It puts every hit in one class and ends with `Open: N`, where N counts the
  lines only reading can decide. The list is called complete only at `Open: 0`. A use is closed only when the
  graph or the source settles it: a resolved edge, a string or comment, or, in Python, the scope rules (a parameter,
  a keyword label, a name its function assigns for itself). Anything else stays open, because a wrong close hides a
  caller while a wrong open costs one read.
- Five skills in the Agent Skills format: call sites, impact, change, safe delete and why. Each is a
  procedure with exact commands, the signals of a graph gap and their fallback, and a gate at the end.
- `code-intel setup --skills` installs the pack: `.claude/skills` with an index block in `CLAUDE.md` for Claude Code,
  and `.agents/skills` with an index block in `AGENTS.md` for Codex and Cursor. The ~340-token index is always loaded.
  It maps each question to its procedure file and states the rules in the form "do X when Y", including that the
  source file wins over any tool output.

## Alternatives

- **Rules only, as `setup` writes today.** They raised graph use but not correctness (the evidence above).
- **Skills without an index.** In a published agent eval, an available skill was never invoked in 56 % of cases and
  gained nothing alone, while an always-loaded index gained the most.
- **Describe the union in prose and let the model merge two lists.** That is the step that failed. A command makes
  it deterministic, and the model only has to decide the lines the command labels open.
- **One router skill with sub-files.** It uses fewer listing tokens, but a skill's name is all that Codex lists, so a
  name has to say what the skill does.

## Evidence

- Tool only, without an agent, on 20 hand-written DEV who-calls and impact tasks (click, rich, code-intel), scored
  with the agent A/B scorer: mean F1 for graph alone 0.636, grep alone 0.724, `sites` confirmed callers 0.693, and
  `sites` confirmed plus open calls 0.772. The agent's job is to decide the open lines.
- Agent level, impact (10 hand-written tasks, Sonnet 5.5, 2 runs each): at ceiling. Grep alone scored 0.95, `setup`
  1.00, so no setup can show a gain there.
- Agent level, localization (50 issue tasks, 10 each in Python, Go, Java, Rust and TypeScript/JavaScript, Sonnet 5.5,
  3 runs each): a FAIL for the pack. Function-level accuracy (all gold functions in the top 10) was 0.449 with grep
  alone, 0.456 with `setup`, 0.442 with `setup --skills` and 0.435 with the pack through the CLI. Paired against grep
  alone, every interval includes 0, and in Python and Rust every setup scored exactly the same. The pack used 24-42 %
  more input tokens. Agents read the localize procedure in 93-100 % of runs, then made 0.6 code-intel calls each: the
  procedure did not change what they did.
- So the pack has no localize procedure: the index gives issue questions a one-line method (Grep the quoted
  messages and names, read around the hits, `where` for a name Grep cannot place). An upgrade removes the old file.
- A separate measurement is planned for exhaustive-site tasks (every function a real rename had to change), the work
  `sites` was built for. Until it reports, there is no measured gain for the pack on any task class.

## Consequences

- A new top-level command, `sites`, and a new `setup` option. Neither changes existing commands or MCP replies.
- The installed files are owned by code-intel (marker line). User text in CLAUDE.md and AGENTS.md is kept, and
  `--remove` restores the repository.
- The index costs ~365 tokens on every request in a repository set up with `--skills`, and the skill list about 290
  more. On localization it did not pay for itself, so `--skills` stays opt-in.
- `sites` reads every tracked text file once per call: about 1.6 s on click. It is meant for a decision, not a hot loop.
