Fixed

- **An edit of a value that Python code names inside a sum at the top of a file is seen by the files that import it.** After `n = 1 + len([cart := Cart()])`
  became `cart := Order()`, who imports `cart` kept the links to `Cart` until it was edited itself.
  - Your next build builds the graph once in full.
