Fixed

- **A class that is used through one built on it is no longer called dead, and neither is a method that runs for an interface.** In TypeScript and JavaScript, with
  `class Sub extends Live`, `new Sub()` and `function start(j: Job) { j.run() }`, `Live` and `Live.run` stood on the list of dead code. A class that is used
  uses what it is built on now, and a method is linked to the one it takes the place of. Existing graphs are rebuilt once.
