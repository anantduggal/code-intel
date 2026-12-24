Fixed

- **"Who uses this class?" names every line, also where it is a type or is imported.** Asked who uses `Mail`, code-intel named the function `send` and the
  file that imports `Mail`, and no line. In Python each type in a header has its line and column now (`send`, at 9, 10, 11), also one
  in quotes, and so has each import that leads to a link in Python, TypeScript, JavaScript and Go, a second one inside a function, too. Existing graphs are rebuilt once.
