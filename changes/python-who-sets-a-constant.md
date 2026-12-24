Fixed

- **Python: who sets a constant is told, with the line and the value.** `conf.MODE = "off"`, and `MODE = "off"` in a function that says
  `global MODE`, stood among those that read it, or nowhere. `callers`, `impact` and the explorer name them as those that set it now, as
  they do for a field. And what stands in a constant is used by that constant: after `TABLE = {"a": table}` the way from `table` goes on to
  who uses `TABLE`; it ended at the file. Existing graphs are rebuilt once.
