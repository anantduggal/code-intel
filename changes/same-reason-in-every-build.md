Fixed

- **Building a commit again gives the same reason why a method counts as used.** Where a class has two bases that each
  lead to another class outside the project, the reason (`may override a method of X`, or `overrides X.method`) could
  name the one or the other, by chance. Which methods count as used does not change.
