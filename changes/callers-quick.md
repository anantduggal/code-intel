Changed

- **`callers` is quicker for names that stand in very many places.** Asked for a method `add` in a project of 1,580 files it took 2.7 seconds, 0.9 now:
  whether a name is a local variable was looked up for `x.add`, too, which never is one, and in the whole file instead of the function around it.
