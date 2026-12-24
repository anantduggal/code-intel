Fixed
- **A TypeScript or JavaScript field that a class sets more than once stands for each value.** With `this.store = new Shop()` in the
  constructor and `this.store = new Order()` in a method, `this.store.save()` was linked to `Shop.save`, for certain; both are
  possible links now. A field that only another method sets had no link and has one, and in `this.store = store` the parameter
  counts, not a `store` of the file. Existing graphs are rebuilt once.
