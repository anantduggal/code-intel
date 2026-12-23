Fixed

- **A stopped review leaves no process behind.** With `CODE_INTEL_REVIEW_AT_ONCE=1` a review builds its two graphs in two processes. When
  the review was stopped in the moment in which one of them started, that one ran on by itself. It now ends with the review.
