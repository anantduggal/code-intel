Added

- **A constant that a change takes away while a file still imports it is a finding in TypeScript and JavaScript, too** (`removed-still-referenced`), as in Python and Go: in `code-intel review`, `pr` and `prepush`, with the places. They said nothing.
  It is raised where the names in the code show that nothing gives the constant any more. Where something else can give the name now, such as a package or an object, nothing is raised, and neither where the whole file is gone from git: an install step can make it.
