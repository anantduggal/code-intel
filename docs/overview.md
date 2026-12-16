# The shape of an area (overview)

`code-intel overview TARGET` answers "what is this part of the codebase?". For a folder, a file or a community it
gives the size, the entry points, the symbols that do the work, what the area depends on, what depends on it, and
the packages it imports. Every line is counted from the graph: no model and no network. It takes about 50 ms for a
folder of 2,000 symbols, and 0.4 s for a whole 50,000-node repository.

```bash
code-intel overview src/shop                 # a folder
code-intel overview shop/cart.py             # a file (the end of its path is enough)
code-intel overview "checkout flow"          # a community, by name or id (see repo://communities)
code-intel overview                          # the whole repository
code-intel overview src/shop --json
```

## Turn it on in the MCP server

`overview` is an opt-in tool, like [`trace`](trace.md), [`span`](span.md), [`why`](why.md) and
[`tests_for`](tests-for.md). You can turn it on by name, with the group `advanced`, or with `all`:

```console
$ CODE_INTEL_TOOLS=core,overview code-intel serve --db .code-intel/graph.db
```

Or set it in `.code-intel.toml` at the repository root:

```toml
[mcp]
tools = ["overview"]    # or ["advanced"]
```

The MCP tool takes `target`, `limit` and `token_budget`, and gives the same answer as the CLI.

## The answer

On click's source (85 ms, about 550 tokens; shortened here, and the last line, communities, left out):

```
Overview of src/click/: 16 files, 530 symbols (333 methods, 111 functions, 65 classes, 21 constants)
Entry points (where other code comes in):
  echo  src/click/utils.py:219  used from 9 files outside
  option  src/click/decorators.py:351  used from 8 files outside
  command  src/click/decorators.py:171  used from 7 files outside
  argument  src/click/decorators.py:323  used from 7 files outside
  Path  src/click/types.py:764  used from 6 files outside
  group  src/click/decorators.py:292  used from 5 files outside
Most called:
  ParamType.fail  src/click/types.py:129  10 callers
  CompletionItem  src/click/shell_completion.py:55  8 callers
  isatty  src/click/_compat.py:571  6 callers
  ...
Hubs (called by many, calling many):
  open_stream  src/click/_compat.py:373  called by 5, calls 6
  BaseCommand.main  src/click/core.py:1010  called by 2, calls 9
  ...
Layout: core.py (129 symbols); types.py (86 symbols); _compat.py (48 symbols); ...
Used by: examples/termui (19 uses); examples/imagepipe (17 uses); ...; tests (725 uses in 29 files)
External: typing (15), gettext (9), sys (8), os (7), typing_extensions (6), io (5), contextlib (5), types (5)
```

How each part is counted:

| Section | What it lists |
|---|---|
| Entry points | The area's symbols that code outside it uses, ranked by how many outside files use them. Then the symbols with no caller in the graph that call the most: what a framework, a CLI or a runtime calls. |
| Most called | The symbols with the most callers. Test code counts only as a caller of test code, so a well-tested function does not outrank a busy one. |
| Hubs | Symbols called by more than one symbol and calling more than one, ranked by callers × callees: where a change spreads both ways. |
| Depends on / Used by | The folders outside the area that its code uses, and that use it, by edge count (calls, imports, inheritance, type uses, routes and renders). Next to a file, these are files. Tests are counted apart, as `tests`. |
| External | The packages the area imports, by the number of its files that import them. |
| Layout | Symbols per top folder or file under a folder; per folder in a community. |
| Communities | The graph's clusters the area's symbols belong to. |

Test code is left out of the lists unless the area is all tests (`code-intel overview tests` lists the tests).
`--limit` sets how many items each section lists (default 6). When the answer is longer than `--budget` (default
1,500 tokens), whole sections are left out and the last line names them; `--json` gives every section.

A target that matches nothing, or several files, gives the nearest paths and community names:

```console
$ code-intel overview termui.py
overview: no single folder, file or community matches 'termui.py'
Did you mean: src/click/termui.py, tests/test_termui.py, examples/termui/termui.py, examples/termui
```

## Limits

- It knows what the graph knows. A call the graph did not resolve (a method on an object whose type is unknown)
  is missing, so the method can show up as "no caller in the graph".
- Community names repeat, as the graph names a cluster after its folders. A name means the largest community of
  that name, and the answer says so; use the id for another.
