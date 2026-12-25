Fixed

- **A long TypeScript or JavaScript file builds in a time that grows with its length.** Five things were gone through anew for each thing in a file:
  its symbols for each value that a function gives back, its declarations for each function that is asked for, its symbols for each call outside
  of a function, a list for each place that fills or reads it, and the names of a long `export { ... }`. A project with a copy of TypeScript's own
  compiler took minutes.
