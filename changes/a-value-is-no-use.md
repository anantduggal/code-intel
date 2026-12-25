Fixed

- **`code-intel sites` no longer takes another object's attribute for the field.** In `Row(x.a)` a value gets into the field `a` by its
  position, and the `x.a` there was listed as a sure use of it: who renamed the field by that list edited a wrong line. So in TypeScript,
  for `new Row(x.a)` where the constructor makes the field, and in Go, for `Row{x.Host}` where the type of `x` is a library's. That the
  function sets the field is told once, by that line as one to decide or by the link. Existing graphs are rebuilt once.
