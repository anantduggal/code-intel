Fixed

- **An import through an index file counts as a use.** In TypeScript and JavaScript `import { Cart } from "./index"`, where the index only says
  `export * from "./cart"`, was a use of the index alone: `callers` and `impact` of `Cart` left the file out. Now they name it, also behind several index
  files, under another name, for a default, for a type, and in another package of the workspace.
  An import of a default that calls make leads to what they wrap: `import Bar from "./nav"` uses `Nav` where nav.ts says
  `export default connect(state)(translated()(Nav))` or `export default new Nav()`, whatever name it is imported under. `export = Shop` is read, too.
