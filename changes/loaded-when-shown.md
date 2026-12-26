Added

- **Who shows a component that is loaded when it is shown?** `const Editor = lazy(() => import("./editor"))` and Next's
  `dynamic(() => import("./editor").then((all) => all.Editor))` hide the component behind a constant, so `callers Editor` said "0 callers", though
  `<Editor />` stood in a file. The tag is linked to the component now, also through `export default lazy(...)`, a loader in another file, and
  Vue's `defineAsyncComponent` and `@loadable/component`, there also for what `resolveComponent` picks. Behind a function that no documentation speaks for the link is a possible one.
  A component that is given out in several wrappers, `export default connect(state)(translated()(Panel))`, is found through all of them.
  Existing graphs are rebuilt once.
