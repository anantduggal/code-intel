Changed

- **`callers` is quicker.** In a project of 1,580 files a usual question takes 0.15 seconds in place of 0.25 to 0.28: to find the links into a name every link of the
  project was walked through. Asked for a method `add`, which stands in very many places, it takes 1 second in place of 3.1: whether a name is a local variable was
  looked up for `x.add`, too, which never is one, and in the whole file instead of the function around it.
