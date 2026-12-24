Fixed

- **"Who calls this method?" names the callers through an interface or a base class in TypeScript and JavaScript.** With
  `class Fast implements Router`, `router.add(route)` on a `Router` may run `Fast.add`. `callers`, `impact` and `trace` of `Fast.add` name
  that caller now, as possible and with `Router.add` as the way there; before, they left it out. Existing graphs are rebuilt once.
