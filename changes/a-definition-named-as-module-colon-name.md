Fixed

- **`"shop.cards:charge"` is linked to `charge`.** Python: a function or class that is named in a string as `module:name`, as entry
  points, plug-in tables and `pkgutil.resolve_name` take it, has its link now, as `"shop.cards.charge"` had. So `callers`, `impact`
  and `tests-for` see who names it.
