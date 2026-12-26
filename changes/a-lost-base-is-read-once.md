Fixed

- **`diff-impact` and the pull-request comment are faster where a class lost one of its bases.** What that base had brought was read from the
  file again for each caller of the class. It is read once.
