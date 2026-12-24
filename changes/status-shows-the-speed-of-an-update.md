Fixed

- **`code-intel status` showed the age of a commit as the speed of an update.** After an edit in a checkout whose last commit
  is two years old it said "commit → queryable p50 63411956.0 s". Now an edit counts with its build time only, and for a new
  commit the time runs from the moment it reached your checkout, by a commit, pull, switch or clone, until the graph has it.
