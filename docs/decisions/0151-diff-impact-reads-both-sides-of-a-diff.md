# 0151. diff-impact reads both sides of a diff

**Status:** Accepted (`code_intel/review/touched.py`, `code_intel/review/removed_uses.py`, `code_intel/review/py_names.py`,
`code_intel/review/ts_names.py`, `code_intel/pr/change_impact.py`, `code_intel/advanced/losses.py`).

## Context

`diff-impact` mapped a diff to symbols from the new side alone. git places a deletion after a line, and that line may
end the function that lost its tail or the function above one that is gone. The report took it as the first. Deleting
unused code from click (#3929) reported 289 symbols that "will break", and none did. Docstrings and comments counted as
code. The MCP tool and the explorer took every symbol of a changed file as changed, and said "will break" of 1,169 on the
same commit. And code that still used a deleted definition, the one thing sure to break, was in no tier.

## Decision

- **Parse the changed files as they were and as they are, and nothing else** (`touched_symbols`). An added line counts in
  the symbol around it now, a removed line in the symbol that was around it.
- **A change in text alone is `text`.** Python is compared by syntax tree, without docstrings; TypeScript and JavaScript
  by code lines. Such a symbol is listed and still selects tests, but starts no traversal.
- **Code that still uses a removed definition will break**, via `REMOVED`, where Python's own rules prove that the name
  means it: the scopes, the imports (also through a re-export or a star import), the class of the object and its bases.
  A use that another definition answers now (a base's method, a builtin) is likely.
- **Where the code does not settle it, the answer is "unclear"**, never "will break" and never "no use": an object of
  unknown class, a module that computes its names, a guard (`except ImportError`, `hasattr`, `TYPE_CHECKING`), a string.
  It is listed and counted, in no tier. No list of words or name length decides this.
- **TypeScript and JavaScript follow the imports of the project's own files.** Any other language is asked by name alone,
  so a use there is always unclear.
- **What the diff changes outside every symbol is said in a note**: a file that does not parse, and code at module level,
  whose readers are not followed.
- **git is asked with fixed options** (`PLAIN_GIT`), so a user's colours or path prefixes change no answer.
- **A caller of the base's method is a direct dependent of a changed override** (via `OVERRIDE`, at 0.6 of the call's
  confidence): `command.format_options()` may run the subclass's. Its own callers are not followed.
- **One function answers for every surface** (`change_impact.read_change` and `dependents`): the report, the pull-request
  comment, the MCP tool and the explorer.
- **`changes` and `tests-for --diff` use the same old side** (`losses`): lines count in the symbol that lost them, or in
  the new one that replaced it.

## Alternatives

- **Tell the two cases apart from the new side.** Not possible: a function that lost its tail and one whose neighbour
  was deleted give the same hunk.
- **Build both graphs in full**, as `review` does. 32 s on a 378-file commit, against 0.2 to 0.5 s of parsing on usual
  ones.
- **Put a use on an object of unknown class in "will break".** On django 65c46d6932, `_check` is called on a loop
  variable whose class only a run can tell, and another class still defines that name. A guess either way would be
  stated as fact.

## Evidence

`test_pr_touched.py`, `test_pr_removed_uses.py`, `test_diff_impact_surfaces.py` and `test_advanced_losses.py`; each case
failed before the change.

## Consequences

- `diff-impact`, `changes` and `tests-for --diff` parse the old side of the files that changed: about 8 ms a file.
- A file that is only renamed does not flag the code that imports its old path.
- A function that is handed on as a value, and read back from a place that no import names (a registry, a queue), is not
  looked at.
