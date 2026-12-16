# Hand-labelled precision set: dead code and name-only CALLS edges

Per-row labels for verdicts produced by code-intel on three public Python repos, each pinned to a commit.
They are used to measure **precision** (is a "dead" symbol really dead? is a name-only call edge really
that call?) instead of counting graph growth.

| file | rows | what was labelled |
|---|---|---|
| `<repo>-dead.tsv` | 40 per repo | a seeded, kind-stratified sample (seed 20261215) of symbols the tool at `d5d1d2c` called **dead** |
| `<repo>-calls-fuzzy.tsv` | 25 per repo | a seeded sample of **global_fuzzy** (name-only, confidence 0.5) CALLS edges from the same build |
| `<repo>-calls-receiver.tsv` | 13 / 10 / 12 (rich / click / code-intel) | a seeded sample (seed 20261215) of the **receiver_method** edges that receiver typing added (`x: T`, `x = T(...)`, `x = T.factory()`, `cls.m()`, inherited methods), one labelling pass |

For the dead and fuzzy sheets, two labellers worked independently and blind to each other: `label`/`reason`/`evidence` (first pass;
adjudicated where needed) and `label_b`/`reason_b`/`evidence_b` (second pass). Agreement on the label was
195/195 rows (Cohen's kappa 1.00 on every sheet) and 193/195 on the reason; the two reason differences
were adjudicated (`adjudication` column).

Receiver sample result: 35/35 correct (rich 13/13, click 10/10, code-intel 12/12).

## Baseline (tool at `d5d1d2c`)
| repo | dead symbols | dead precision (labelled) | fuzzy-edge precision (labelled) |
|---|---|---|---|
| pallets/click 8.1.8 | 409 | 1/40 = 0.025 | 25/25 = 1.00 |
| Textualize/rich v13.9.4 | 663 | 0/40 = 0.00 | 17/25 = 0.68 |
| code-intel `d5d1d2c` | 237 | 1/40 = 0.025 | 25/25 = 1.00 |

Why the verdicts were wrong (reasons on the 118 false "dead" rows): missed in-repo calls 69 (calls on
`self`/instances/aliases, function-local imports), value references 27 (callbacks, dict/list registries,
constant reads, defaults, base classes), framework/protocol/override calls 15, registrations 5, public API 2.

## Reproduce
```bash
git clone --depth 1 --branch 8.1.8 https://github.com/pallets/click /tmp/click
code-intel build --repo /tmp/click --db /tmp/click.db
uv run --python 3.12 python eval/score_labels.py --db /tmp/click.db --repo click
```
(`rich`: tag `v13.9.4`; `code-intel`: check out `d5d1d2c` into a separate directory and build that.) The labels
are fixed to the subject repo's commit; the tool under test may change. Rows are matched by `qualified_name`.

## Repos and repo type
| repo | tag / sha | type | what counts as a use |
|---|---|---|---|
| pallets/click | 8.1.8 (`934813e`) | library | in-repo uses **and the public API** |
| Textualize/rich | v13.9.4 (`43d3b04`) | library | in-repo uses **and the public API** |
| code-intel | `d5d1d2c` | application (CLI + MCP server) | in-repo uses only (no public-API rule) |

**Public API** (libraries only):
- the name has no leading `_`;
- it is defined in a module inside the package (`src/click/…`, `rich/…`);
- no path component starts with `_`, except `__init__.py` and `__main__.py`;
- for a method, its class is public too.
Code under `tests/`, `examples/`, `docs/` or `tools/` is never public API.

## Sheet 1: `<repo>-dead.tsv` (the tool said `dead`)
Question: **if this symbol were deleted, would anything break or change?** That covers the shipped program, the public
API (libraries), and the repo's tests, examples or docs build.

- `label`:
  - `dead`: nothing would break;
  - `alive`: something would break;
  - `unsure`: say why in `evidence`.
- `reason`: the **first** that applies, in this order:
  1. `in_repo_call`: called somewhere in the repo (any file, including through an alias, a module attribute such as
     `mod.fn()`, an instance or an inherited lookup).
  2. `in_repo_reference`: used as a value (in a dict or list, passed as a callback or key, used as a default, a constant
     read, `isinstance`, a type annotation used at runtime, `__all__`).
  3. `registration`: a decorator or call registers it: a CLI command or group, a route, a signal or hook, a plugin.
  4. `entry_point`: run as a program: `if __name__ == "__main__"`, a console script in `pyproject.toml`/`setup.cfg`, an
     example script's command.
  5. `override_or_protocol`: called implicitly by a base class, a framework or the language: dunders, protocol methods
     such as `__rich_console__`, an override of a method that is called through the base.
  6. `dynamic`: dispatched by string (`getattr`, a name lookup). Cite the line.
  7. `public_api`: libraries only; see the definition above.
  8. `test_only_use`: the only uses are in tests. Label it `alive`, because deleting it breaks the tests.
  9. `none`: no use found. The label is `dead`.
- `evidence`:
  - for `alive`: one `path:line` of the use;
  - for `dead`: the exact searches you ran (for example `git grep -n -w add_alias`) and what you ruled out (strings,
    `getattr`, docs).

## Sheet 2: `<repo>-calls-fuzzy.tsv` (the tool linked caller → callee at confidence 0.5, by name only)
Question: **at `caller_file:line`, does the call really invoke `callee` (the symbol defined in `callee_file`)?**

- `label`: `correct`, `wrong` or `unsure`.
- `reason`, one of:
  - `correct_import`: the name is imported from the callee's module, including a function-local import;
  - `correct_same_module`;
  - `correct_other`: explain;
  - `wrong_shadowed`: a local variable, parameter or nearer definition binds the name;
  - `wrong_other_symbol`: the call binds to a different in-repo symbol with the same name;
  - `wrong_external`: the call binds to the stdlib or a third-party package;
  - `wrong_recursion`: the call is a recursive call to itself, and the callee is a different same-named function;
  - `wrong_other`: explain.
- `evidence`: the `path:line` of the import, definition or binding that the call actually resolves to.

## Rules for labellers
- Read-only. Use `git -C <repo> grep -n …` (tracked files only) and read files; never run the repo's code.
- Keep the TSV exactly as given: tab-separated, the same columns and row order. Fill only `label`, `reason` and
  `evidence`, and keep tabs and newlines out of the evidence.
- Work blind: don't open any other labeller's files.
