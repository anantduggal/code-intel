Fixed

- Review, PR reports and diff impact treat remaining uses of a deleted file that the reviewed head ignores as unclear. They still report the use so reviewers can check whether the source is generated.
  Review reports a broken use of a TypeScript or JavaScript constant when it can trace it to the deleted source. A matching declaration makes the use unclear.
