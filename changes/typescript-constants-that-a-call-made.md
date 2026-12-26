Fixed

- **TypeScript and JavaScript: a constant that a call made has its users.** `const buttonVariants = cva(...)` and `const Menu = Primitive.Root` with
  `export { buttonVariants, Menu }` at the end of the file, as shadcn/ui writes its components, had no callers, nor had `new User()` with
  `const User = model("User")`. Such a constant is a symbol now, and a name for what it holds: who uses it is linked to it, and to the function or
  class behind it as before. A component that is given out in several wrappers, `export default connect(state)(translated()(Panel))`, is found
  through all of them. An interface that has the name of a constant keeps what it extends; a constant that is exported where it is made has that
  link, too. Existing graphs are rebuilt once.
