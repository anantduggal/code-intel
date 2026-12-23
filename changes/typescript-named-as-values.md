Fixed

- **A TypeScript class that code names without `new` has a user.** `controllers: [Shop]`, `{ provide: Shop }`, `show(Shop)` and `x instanceof Shop` had no link
  to the class, so a review saw no use of it. Nor had an enum whose value is read, `Kind.Big`, or a function inside another one that is handed on. Existing
  graphs are rebuilt once.
