Fixed

- **`code-intel dead` no longer calls the methods dead that React, Node or the browser calls on your TypeScript and JavaScript classes.**
  `componentDidCatch` of an error boundary, `componentDidMount`, `_transform` of a stream, `connectedCallback` of a custom element: nothing
  in your project calls them, so they were listed as dead, and what only they call with them. A method of a class that is built on one from
  outside of your project, or that `implements` a type of a package, now stays off the list, as it does in Python, and the reason names that
  base. Private methods are listed as before.
  - A class on a base that a CommonJS file gives as a whole (`module.exports = Model`, `const Model = require('./model')`) is linked to that
    base, as it was where the file exports the class by its name.
