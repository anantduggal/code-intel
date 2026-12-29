Fixed

- **Python: after an update, every file that uses a class or a function gets the new links, not only the first one.**
  Give a base class a constructor that stores a value, or replace a shared `T = TypeVar("T")` by a class, in a file
  that the callers do not import themselves. Before, `code-intel callers` and `impact` could leave out some of these
  callers until their own files were edited or the graph was built anew. A whole build could lose links, too: what
  `def find(kind: T) -> T` gives back was read with the imports of the function that called it first, so one caller
  that imports another `T` itself could take the links from all of them. The first build after this change builds the
  whole graph once.
