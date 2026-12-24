Fixed

- **`code-intel sites --name price` prints the lines that name it without a call again.** Where the graph knows whose name it is, as in `key=price`, such
  a line was only counted, without its file and its number.
