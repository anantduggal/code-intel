Fixed

- **The graphs that `code-intel review` keeps in a project no longer pile up.** Each commit that it looked at left one in `.code-intel/review-cache`, 30 MB for
  code-intel itself and up to 280 MB in a large project, and nothing ever deleted one. The six that were used last stay now, whatever version of code-intel
  wrote them, and what a review left that was killed while it wrote goes as well.
