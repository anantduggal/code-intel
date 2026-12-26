Fixed

- **Who imports a Python helper that you delete is told again.** `scripts/util.py` goes, and `scripts/run.py` still has `from util import rate`:
  `review` said nothing. It warns now, with the line: "`rate` went with scripts/util.py: scripts/run.py:1 breaks, unless something outside the
  repository gives `util`". An installed package can have that name, and nothing in a project says that none does, so it is no error; a module at the
  top of the repository was called one and is not any more, unless the project is itself installed under that name. `diff-impact` and `pr` say
  the same beside the line, under the unclear uses. Nothing is said where another file of the project gives the module now.
