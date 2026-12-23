Fixed

- **A chain of Python calls has the same links however its lines are broken.** With `q` on one line and `.keep(1)` and `.keep(2)` on
  the next ones, or a comment between them, the second call was in no answer: not in `callers`, not in `impact`, not in the review.
