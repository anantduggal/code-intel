Fixed

- **A stopped review leaves no process behind.** With `CODE_INTEL_REVIEW_AT_ONCE=1` a review builds its two graphs in two processes. When
  the review was stopped in the moment in which one of them started, or twice in a row, one could run on by itself. Both now end with
  the review.
