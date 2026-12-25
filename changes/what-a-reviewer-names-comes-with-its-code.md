Changed

- **A model that reviews with code-intel's graph gets the code that it asks for.** With `code-intel review --graph-tools` a model that lacked a function
  to judge a place could name it, and got its first six lines. `context` now gives the whole code of a function, method, class or constant, then a
  line for each thing that it uses and for each that uses it. It takes a field, a key or a column, too (the lines where it stands), a file, a
  place such as `shop/cart.py:120-180`, a name with its file in front, or a few words where the name is not known. `callers` shows the text of
  each use, and also who renders a component, hands a function on, extends it, names it as a type, reads a field or sets it. Both take several
  names at once. `search` looks for a pattern in all files. The tools answer for 300 seconds, then the model is told to decide.
