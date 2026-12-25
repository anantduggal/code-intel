Fixed

- **TypeScript and JavaScript: a constant that a call made is a symbol wherever it is used.** `const buttonVariants = cva(...)` and `const Menu = Primitive.Root` with
  `export { buttonVariants, Menu }` at the end of the file, as shadcn/ui writes its components, had no callers, nor had `new User()` with `const User = model("User")`.
  Existing graphs are rebuilt once.
