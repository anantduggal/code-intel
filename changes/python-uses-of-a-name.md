Fixed

- **Python: "who uses this?" names every place that reads a class, a constant or a function.** `except BadParameter`,
  `pytest.raises(BadParameter)`, `isinstance(x, Order)`, `ParameterSource.DEFAULT`, `if size > LIMIT`, `f"{LIMIT}"`, a table at the top of a
  file, a decorator's arguments and `case kinds.LIMIT` had no link, so a text search found users that `impact` and `callers` left out. Now
  the def around each place is linked, with its lines; also through the module (`kinds.LIMIT`) and where it is set from outside
  (`kinds.LIMIT = 9`). Every def of an `@overload`
  counts, and `type(self).size = 4` sets the field. Existing graphs are rebuilt once.
