Fixed
- **The links of React components and hooks have their lines.** Where only one component or hook in the project had a name,
  the link from the component that uses it had no line and no tier, and `trace` could not say where it is used. With
  `--frontend`, an update could also store such a link differently from a full build when another file got a component of
  the same name. A
  component that renders itself has no link to itself any more, as with functions. Existing graphs are rebuilt once.
