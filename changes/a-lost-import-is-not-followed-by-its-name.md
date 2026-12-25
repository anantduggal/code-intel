Fixed

- **A change that takes an import out is looked at in seconds, not minutes.** When a file no longer imports `json`, others may have taken it from there, and
  `diff-impact` and `review` look for them. They went on through every file that has a `json`, also through those with an `import json` of their own: one
  line that went led to 1,150 modules. They go on only through files that import the name from the one that lost it.
