Changed

- **A build of a Go project reads only what it asks for of other modules.** One question about a package of another module had all that it
  declares read: 43,140 names in a build of GitHub's CLI, of which it asks for at most 1,991. Now the names are looked up, and a declaration
  is read when a call, a type or an alias leads to it. The graph is the same.
