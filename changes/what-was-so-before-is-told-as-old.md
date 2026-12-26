Fixed

- **What a review with the graph has shown to be so before the change is told as an old problem.** The second look can answer a finding with a line that the change took away, and is asked to write it as
  `shop/cart.py:b12`. The review looked for that line in the new file alone, did not find it, and told the finding as a problem of this change. Now it stands with the old ones, with the reason and
  the line. That has to be a line of code that the change took away, and none of a test.
