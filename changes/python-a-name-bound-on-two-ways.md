Fixed

- **Python: `try: from ._version import version`, `except ImportError: version = None` names both.** Who reads `version` was linked to the
  variable of this file for certain, and never to the one that the import takes. Now each statement that may have bound the name last
  counts, also a star import, and each is told as possible; one that surely comes last is certain. `callers` of a function of that name leaves
  such a line to read. Existing graphs are rebuilt once.
