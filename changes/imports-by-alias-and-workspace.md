Fixed
- **TypeScript and JavaScript imports through an alias or a workspace are linked.** In a project that imports by `@/lib/pay`,
  as `create-next-app` sets it up, or by any other alias, by `baseUrl`, or from a package of an npm or yarn workspace, the
  import and the calls through it had no link. `callers` and `impact` left those uses out without a word. An import now
  leads where `tsconfig.json`, `jsconfig.json` and `package.json` say, in the order TypeScript uses. Existing graphs are
  rebuilt once.
