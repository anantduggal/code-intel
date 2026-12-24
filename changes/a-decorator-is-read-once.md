Fixed

- **A class whose decorator is long no longer slows a review down.** For each use of such a class the decorator was walked again for each time
  it names something: 9 seconds for one use with a decorator of 2,000 branches, and the same for the next.
