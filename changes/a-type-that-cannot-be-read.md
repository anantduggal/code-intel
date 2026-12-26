Fixed

- **A TypeScript project is built whose request options hold an imported value of type `any`, `unknown`, `object` or of a package's type.** The build
  ended with "'NoneType' object has no attribute 'type'", and the project had no graph.
