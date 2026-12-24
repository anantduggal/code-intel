Fixed

- **An unused class is listed as dead code also when it implements something.** In Python, TypeScript, JavaScript and Go, a class that implements a protocol
  or an interface counted as in use for that alone, and so did a method that implements one of theirs. Now such a method lives as long as something uses its
  class or a class built on it, and what a class implements says nothing about whether anybody uses it.
