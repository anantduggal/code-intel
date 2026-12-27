Fixed

- **Stopping a review wakes it while it waits for Codex or the final checks.**
  A stop delivered to another thread could leave the review waiting for that work to finish.
