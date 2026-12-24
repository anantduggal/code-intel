Fixed

- **`context` no longer shows the first half of a function as if it were all of it** when the file has a syntax error of three kinds: a
  `}` too many in a TypeScript method whose next lines begin with `this.`, a line of Python left at the margin in the middle of a function,
  such as `import pdb; pdb.set_trace()`, and a `{` of Go on a line of its own. It names the line with the fault, and that is the line
  itself now, not the first one of the function around it. The signatures above a TypeScript function that has several are shown with it.
