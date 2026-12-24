Changed

- **A review is ready sooner.** For each changed function it asked git again whether the clone is cut, which formatting commits the project
  lists, and for the message of commits it had read already. Now each thing is asked once a review, and the lines of one question go into
  one `git blame`. The review says the same, but for a file that `.gitattributes` gives a `textconv`: who wrote a line is now asked of the
  file's own lines, no longer of the converted ones.
