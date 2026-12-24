Fixed

- **Python: a call through another name of a function or class has its links.** After `Old = Order` or `insert = add` in a module, `Old()` and
  `insert()` had no link at all, in the file itself and through an import. Now `callers Order` names who writes `Old()`, and `Old` is a symbol
  that can be asked for: `callers`, `impact` and `sites` name who calls it, hands it on, writes a type with it or a class below it. Before, a
  variable of a module was a symbol only when its name was written in capitals, and a call of `OLD()` ended there. After
  `try: from fast import add as insert` / `except ImportError: insert = add`, `insert()` leads to both, not to the import alone.
