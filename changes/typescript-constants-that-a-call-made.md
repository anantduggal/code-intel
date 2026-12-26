Fixed

- **TypeScript and JavaScript: a constant that a call made has its users, and a component that is loaded when it is shown has the pages that show
  it.** `const buttonVariants = cva(...)` and `const Menu = Primitive.Root` with `export { buttonVariants, Menu }` at the end of the file, as
  shadcn/ui writes its components, had no callers, nor had `new User()` with `const User = model("User")`. Such a constant is a symbol now, and a name
  for what it holds: who uses it is linked to it, and to the function or class behind it as before. `const Editor = lazy(() => import("./editor"))`
  and Next's `dynamic(() => import("./editor").then((all) => all.Editor))` hid the component behind the constant, so `callers Editor` said "0
  callers", though `<Editor />` stood in a file. The tag is linked to the component now, also through `export default lazy(...)`, a loader in another
  file, and Vue's `defineAsyncComponent` and `@loadable/component`, there also for what `resolveComponent` picks. Where one of several can be loaded,
  `import("./a").catch(() => import("./b"))`, or behind a function that no documentation speaks for, the link is a possible one. A component that is
  given out in several wrappers, `export default connect(state)(translated()(Panel))`, is found through all of them. Existing graphs are rebuilt once.
