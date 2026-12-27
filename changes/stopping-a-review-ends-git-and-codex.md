Fixed

- **Stopping a review by Codex ends it within a few seconds and leaves nothing behind.**
  A search in git's history that had begun kept it alive until it was killed after five seconds,
  and its temporary folders stayed.
