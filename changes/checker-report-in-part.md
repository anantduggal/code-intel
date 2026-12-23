Fixed

- **Python with the type checker: one that was killed takes no link away for good.** A checker that the system ended while it worked, or a full
  disk, left links out without a word or stopped the build, and they stayed away until somebody edited a Python file. Now the next command asks
  it again, also when nothing was edited.
