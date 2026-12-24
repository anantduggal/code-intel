# What changed lately (changes)

`code-intel changes TARGET --since POINT` answers "what changed here, and next to it, since then?". TARGET is a
symbol, a file, a folder, or nothing for the whole repository. POINT is a ref (a tag, a branch, a sha) or a date. It
reads local git history; nothing leaves the machine.

| Command | What changed in |
|---|---|
| `code-intel changes Context.invoke --since 8.0.0` | a symbol since a release |
| `code-intel changes src/shop --since "30 days ago"` | a folder over the last month (the default window) |
| `code-intel changes shop/cart.py --since 2026-11-01` | a file since a date |
| `code-intel changes --since v2.1.0 --json` | the whole repository, as JSON |

## Turn it on in the MCP server

`changes` is an opt-in tool, like [`trace`](trace.md), [`why`](why.md) and [`tests_for`](tests-for.md). You can turn
it on by name, with the group `advanced`, or with `all`:

```console
$ CODE_INTEL_TOOLS=core,changes code-intel serve --db .code-intel/graph.db
```

Or set it in `.code-intel.toml` at the repository root:

```toml
[mcp]
tools = ["changes"]    # or ["advanced"]
```

The MCP tool takes `target`, `since`, `max_commits` and `token_budget`, and gives the same answer as the CLI. It
needs the repository root, which the server gets from its `--repo`.

## The answer

On click 8.1.7:

```
$ code-intel changes Context.invoke --since 8.0.0
changes: Context.invoke  src/click/core.py:732-783, since 8.0.0 (9da166957f, 2021-05-11)
2 commits touched it (1 mechanical folded), newest first:
  662a30e4ee 2021-10-10 David Lord  invoke type casts default values
Symbols changed (lines added / removed, today's lines):
  Context.invoke  src/click/core.py:732  +10 -2
Changed around it (its callers and callees):
  caller MultiCommand.invoke  src/click/core.py:1654  +4 -4

$ code-intel changes src/click/shell_completion.py --since 8.1.6
changes: src/click/shell_completion.py, since 8.1.6 (3793f5b2d7, 2023-07-18)
3 commits touched it, newest first:
  af2da1ef9b 2023-08-08 Shantanu  Fix incorrect passing of flags to re.sub
  d9db70cabd 2023-07-29 Olivia Kinnear  bash version support shows warning instead of error
  3c1529e6bc 2023-07-19 Peter Dragun  add back semicolons in fish script
Symbols changed (lines added / removed, today's lines):
  BashComplete._check_version  src/click/shell_completion.py:305  +7 -4
  BashComplete  src/click/shell_completion.py:298  +1 -1
  ShellComplete.func_name  src/click/shell_completion.py:229  +1 -1
```

How each part is read:

| Part | What it is |
|---|---|
| The window | From the commit `since` names to HEAD. A date means the last commit before it, and the header shows the commit and date the window starts from. |
| Commits | The window's commits that touched the target, newest first. For a symbol, these are the commits that changed its current lines (`git log -L`), not every commit to its file. PR and issue numbers and stated reasons are read by [`why`](why.md)'s rules, and mechanical commits (formatters, typing passes) are folded. |
| Symbols changed | The net diff from the window's start to HEAD, counted on today's lines so they match the graph, ranked by lines added and removed. A change counts in the innermost symbol around it, so a class's methods show apart from the class. A symbol whose every line is new is marked `new`. A moved file counts only its edits, not its every line, and the commits list its edits from before the move. |
| Changed around it | For a symbol: its direct callers and callees that changed in the window. A regression next door is the usual suspect. Tests that call it are counted in one line, not listed. |
| Other files | Changed files in the target that no symbol accounts for: docs, config, deleted files. A file that moved out of the target is not listed; the commit that moved it is. |

## Reading `since`

git reads almost any text as a date: "garbage" is now, and "8.1.6" is a date in 2006. So `since` is read as a ref
first. When it is not a ref, it is read as a date only when it reads like one: words with a space ("30 days ago",
"last week"), an ISO date (`2026-11-01`), or `yesterday`. An ISO date is that day's local midnight (an ISO date and
time, that local time on that date), whatever the hour the command runs. The date must be in the past. Anything else
is an error that says so. Ranges (`A..B`) are refused: the window always ends at HEAD, where the graph's lines are.

## Limits

- The window ends at HEAD. If the graph was built from another state, its line numbers can be off by the
  difference; rebuild, or use the MCP server's freshness header.
- A commit brought in by a merge is shown with the PR number its own subject gives. The merge's PR, which `why`
  finds by walking merges, is not looked up here yet.
- A removed line counts in the symbol that was around it. When that symbol is gone, it counts in the new one that
  replaced it (a rename), else in the class or function around it that is still there, else in none.
