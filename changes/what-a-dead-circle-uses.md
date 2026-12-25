Fixed

- **What only a dead circle uses is dead too.** Two functions that call each other, and that nobody else calls, were found. What only they
  call stayed "alive: has live callers".
