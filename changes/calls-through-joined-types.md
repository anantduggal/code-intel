Fixed
- **A call through a TypeScript type `A & B` is linked.** Its methods had no link, nor had those that an interface inherits
  from its second base. In Yarn's own repository, 2,454 of the 3,944 calls from other packages into its file system
  package that had no certain link have one now. Where several parts of the type declare the method, each gets a possible
  link. Existing graphs are rebuilt once.
