Added

- **`code-intel review` holds a call against what it reaches now.** Change one import line, so that `price` comes from another
  module, or take a method from a class whose base has one of that name, and each call that no longer fits its arguments is
  reported, also in files the change does not touch. Until now only calls on changed lines, and those of a definition that itself
  changed, were checked. The message says which definition the calls reached before.
