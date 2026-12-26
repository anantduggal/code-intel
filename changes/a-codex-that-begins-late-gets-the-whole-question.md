Fixed

- **A review by Codex no longer waits 15 minutes for nothing.** When Codex took more than two seconds to read its question, as on a busy machine, it got only the beginning of it and waited for the rest, which never came. That
  step of the review ended after 900 seconds without an answer; where it was the first one, there was no review at all. Now the whole question lies ready before Codex starts.
