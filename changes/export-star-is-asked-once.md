Fixed
- `code-intel build` follows `export *` in TypeScript and JavaScript in one step for each module and name. In a project
  whose barrels export each other, the time doubled with every level. A name is now also followed through any number of
  modules, and one that two `export *` give differently has no link at any depth.
