Fixed

- **A function that you rename to `_key`, with a new `key` in front of it, is not told as broken.** A review said that the helper inside it was
  removed and still called: it looked for the call in the new function that has the old name. Each line is asked by the function it stands in now.
