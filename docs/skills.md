# Agent skills: `setup --skills` and `sites`

Coding agents answer "who calls X" in one of two ways. They grep, and cannot tell `ctx.fail(` from `self.fail(` without
reading every line. Or they ask the graph, and then trust a list that misses what the graph cannot see: a call inside
a nested function, a dynamic call, a file in a language the graph does not parse. `code-intel setup --skills` gives an
agent procedures that use both, and a command that joins them.

```console
$ code-intel setup --agents claude,codex --skills
created   .mcp.json
...                                                  (setup's own lines first)
created   .claude/skills/code-intel-call-sites/SKILL.md
...
updated   CLAUDE.md
created   .agents/skills/code-intel-call-sites/SKILL.md
...
updated   AGENTS.md
```

**Measured so far.** On 50 localization tasks in five languages (Sonnet 5.5, 3 runs each), the pack did not help:
function-level accuracy was 0.442 against 0.449 with grep alone, at 24-42 % more input tokens. On 10 impact tasks
every setup was at or near the ceiling. `--skills` is opt-in. A measurement on exhaustive-site tasks (every function a
real rename had to change) is planned; until then, no gain is shown for any task class.

## What is installed

| Agent | Skills | Always-loaded index |
|---|---|---|
| Claude Code | `.claude/skills/code-intel-*/SKILL.md` | a managed block in `CLAUDE.md` |
| Codex, Cursor and others | `.agents/skills/code-intel-*/SKILL.md` | a managed block in `AGENTS.md` |

The index names for each kind of question the command that prints its procedure, `code-intel skill NAME`. A skill file holds its name,
when to use it, and the same command. So the agent always follows the procedure of the version that is installed, and nothing in the
project gets old when code-intel is upgraded. That costs it one request more than a procedure in the file, which it read together with its
first look at the code. An issue or stack trace gets a one-line method instead (Grep the quoted messages and names, read
around the hits, `code-intel where` for a name Grep cannot place): a localize procedure cost tokens and changed
nothing on 50 localization tasks, so the pack no longer has one. Behind each procedure stand five rules:

1. A caller list is complete when the answer says so (`Whole` from `impact`, `Open: 0` from `sites`), or when every line that it leaves
   open has been read and decided. The names in an answer of `impact` are not looked up again: it has followed them, to the depth that was asked for.
2. A call inside a nested function belongs to the nested function.
3. Literal text (an error message, a string, a config key) is found with plain Grep.
4. When the graph, grep and the source disagree, the source file wins, and the disagreement is reported.
5. Commands that do not depend on each other run in one message.

The index is there because agents often do not invoke a skill they have. In one published agent eval, an available
skill was never invoked in 56 % of cases, while an always-loaded index was always read.

| Skill | For |
|---|---|
| `code-intel-call-sites` | who calls X, every use of X, before renaming X or changing its signature |
| `code-intel-impact` | what breaks if X changes, its callers two levels up, which tests to run |
| `code-intel-change` | removing a flag, dropping, renaming or migrating an API, changing a config key: every site |
| `code-intel-safe-delete` | whether X is dead and can be deleted |
| `code-intel-why` | why X is written this way, whether a workaround is still needed |

Each skill is a numbered procedure with the exact read-only commands. It lists what signals a gap in the graph and
what to do about it, and ends with a checklist the agent ticks before answering.

`code-intel skill` lists the procedures.

Every installed file ends with a marker line. Running setup again rewrites only marked files, and `--remove` takes
them out. A file there without the marker is someone else's. It is reported as `refused` and never touched, and
setup exits with code 1. `--dry-run` shows the changes without writing them.

## `code-intel sites`: the graph and a word search, joined

Inside a clone of pallets/click 8.1.8:

```console
$ code-intel sites Context.fail
sites of src.click.core:Context.fail (Method, src/click/core.py:685); names searched: fail
47 text hits classified (+3 in tests: --tests lists them); nothing is dropped.

CALLS THE TARGET (graph-confirmed) (3)
  src/click/core.py:1420  in Command.parse_args  ctx.fail(
  src/click/core.py:1677  in MultiCommand.invoke  ctx.fail(_("Missing command."))
  src/click/core.py:1755  in MultiCommand.resolve_command  ctx.fail(_("No such command {name!r}.")...

UNRESOLVED CALLS: read each line; the receiver's type decides (2)
  examples/aliases/aliases.py:68  in AliasedGroup.get_command  ctx.fail(f"Too many matches: ...")
  examples/validation/validation.py:19  in URL.convert  self.fail(

CALLS ANOTHER SYMBOL WITH THIS NAME (15): not the target, per the graph
  -> ParamType.fail (src/click/types.py): 15 lines in BoolParamType.convert, Choice.convert, ...
...
Direct callers, graph-confirmed (3): src/click/core.py:Command.parse_args, ...
Open: 2 line(s) to decide by reading (unresolved calls, other references, name strings, graph-only). Until they are
decided, the caller list is a lower bound.
```

The command takes the graph's edges into the symbol, and into every other symbol with the same name. It joins them
with a whole-word search of the repository's files (git's tracked and untracked-but-not-ignored files, or every file
outside git). Every hit lands in exactly one class:

| Class | Meaning |
|---|---|
| calls-target | the graph resolves the call on this line to the symbol (or this def's call of it on the same receiver); `(uncertain)` where it may also reach another definition, such as an override |
| calls-other | the graph resolves it to a different symbol with the same name, which is named |
| linked | only with `--name`: a use that is not a call, and the graph knows which symbol it means |
| unresolved-call | a call or a decoration the graph has no edge for: read the line |
| decorator | `@name`, resolved by the graph to the symbol |
| reference | a use that is not a call (passed, assigned, an attribute) |
| name-string | a string that is exactly the name (`getattr`, a registry, a config key), or code that runs it (`lib.pay(4)` for `python -c` or `eval`) |
| elsewhere | a word in code that the language keeps from naming the target: outside the function in which it is defined for a function in a function with which nothing is done but to call it; `<main>` in JSX. Never a string |
| module | a word in the path of an import that says by name what it brings in: `from a.total import x`, `import "a/total"` in Go. `require("./total")` and `export * from "./total"` stay open |
| closes | the end of an element, `</Total>`: its beginning is the use |
| import, definition | an import or re-export; a `def` / `class` of the name |
| local | Python: a parameter, a `name=` label, or a name its function assigns for itself; never the symbol (not with `--name`) |
| text | prose in a string or a comment (in C-like languages, a trailing `//` or `/*` comment too) |
| unindexed | a file in a language the graph does not parse (docs, config) |
| graph-only | an edge into the symbol from a def with no code use of a searched name (an alias, a dynamic call, a value given by its position) |

A Python hit is credited to its innermost def, read from the source, so a call inside a nested function names
`outer.inner`. Import aliases (`import x as y`) are searched too. The last line gives the number of open lines
(unresolved calls, references, name strings and graph-only edges). Only `Open: 0` calls the caller list complete.

With `--name` a plain word is asked for, so each line that has it is printed, the calls under the symbol that each one reaches. A section shows 40
lines, one of prose 8; the last line says how many are not listed, and which `--limit` lists them.

A use is closed only when the graph or the text settles it. A code file the graph lacks (written since the build, or
excluded from it) is read as code, so its uses are open, and a note names it. A module-level caller is listed as
`path:<module>`.

Languages: the same classes hold on Python, TypeScript/JavaScript, Go, Java and Rust (a spec builds one small repo in
each). The build indexes TypeScript/JavaScript only as a `--frontend` repository, whose paths the graph stores under
`frontend/`; `sites` reads the build manifest and reports the files under the repository you search, so build a
TypeScript repository with `code-intel build --repo . --frontend .`.

Options: `--tests` lists hits in test files. `--alias NAME` also searches another name. `--name` searches a plain
word with no graph symbol (a flag, a config key). `--json` prints machine-readable output. `--limit N` sets the lines
shown per section. SYMBOL is a name, `Class.method`, `path:line` (the def holding that line) or a node id.

[ADR 0095](decisions/0095-agent-skills-and-sites.md) records the design and its evidence.
