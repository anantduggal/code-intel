# 0169. The rules for agents come from the installed version

**Status:** Accepted. Refines [0095](0095-agent-skills-and-sites.md).

## Context

`code-intel setup` copied which tool answers what into `CLAUDE.md`, `AGENTS.md` and Cursor's rules, and `--skills` copied whole procedures into
skill files. Both stayed as they were on that day. After an upgrade the agent went on by the old text: it asked tools by rules that the new
version had changed, and nothing told the user to run `setup` again.

What a client hands to its model decides where such a text can live. Claude Code gives the main agent the first 4,096 characters of a server's
instructions (2,048 before its version 2.1.296) and a subagent none; a general subagent gets `CLAUDE.md` and the descriptions of the tools
that are marked `anthropic/alwaysLoad`. Codex hands on all of the instructions.

## Decision

1. **The rules have one source** (`code_intel/agent/rules.py`). The server gives them in its instructions, for the tools that it serves, and
   `code-intel rules` prints them.
2. **A file in a project says only what does not get old**: that there is a graph and a server, that the server says which tool answers what, and
   the command for an agent that gets no instructions. A skill file holds its name, when to use it, and `code-intel skill NAME`, which prints
   the procedure.
3. **The server says that its words hold** over an older block and older skill files: the same sentence in the instructions and in the description
   of one tool, so that a subagent reads it, too. A server and a question write nothing into a project.
4. **A build or setup that a person runs renews** the blocks and skill files that are there and carry our marks, and names each. Not a build
   in CI (`CI` is set), which would change files under version control; not a read-only file, nor what a link leads to, which only `setup`
   writes. The options of a block are read from the block, not from the settings beside it, which are often not in git: else each checkout
   would write another one.

## Alternatives

- **Tell the user to run `setup` again.** The old text goes on until they do.
- **Let the server renew the files.** A question would change files under version control.
- **All in the instructions, nothing in the files.** A subagent of Claude Code would have no rules at all.
- **The rules in the descriptions of the tools.** Each request carries them for the subagents, too, which use few of them.

## Evidence

Claude Code 2.1.358 and Codex 0.137.0 on macOS, one run each, with a stand-in for the model that keeps what it is sent. The project was set up by
the version before, with its rules marked; the server was the new one.

| who | sentence that the new words hold | new rules | old rules in the project's file |
|---|---|---|---|
| Claude Code, main agent | yes | yes | still there |
| Claude Code, subagent | yes, in a tool's description | no | still there |
| Codex | yes | yes | still there |
| Claude Code, subagent, after a build by hand | yes, in a tool's description | by `code-intel rules` | gone |

`git status` was empty after the first three. Not measured: whether a model follows the sentence, and Cursor.

## Consequences

- An agent's first message has about as much text as before: the instructions of the default tools go from 79 to 2,689 characters, the block in
  the project from 2,821 to 479. A client without `setup` gets the rules now, too.
- A procedure costs an agent one request more: before, it read the file together with its first look at the code.
- A subagent of Claude Code in a project with old files knows that the new words hold, but reads the new rules only once somebody has run a build
  or `setup`.
- Who has an older code-intel, in a team that has the block in git, has neither the rules in it nor the command that it names until they upgrade.
  The command has to be on the path, as `code-intel review-context` in the old block had to be.
- A Claude Code before 2.1.296 cuts the last of the instructions: most of the rule for `sql`, and the general rules behind it.
- An older block of a server without all of the default tools (`--tools callers`) is renewed with the rules for the default ones, until `setup` runs again.
- The files are renewed before the graph is built, since it reads them. A build that breaks off later has renewed them, and says so.
- An open window keeps the instructions of the server that it started with.
