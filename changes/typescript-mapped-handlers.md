Fixed

- Calls to handlers created by mapping over a list of TypeScript builders link to the possible handler bodies.
  A function taken from a returned object keeps the types from its defining file.
