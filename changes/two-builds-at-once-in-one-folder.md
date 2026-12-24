Fixed

- **Two agents that ask at the same moment both get their answer.** After an edit the second one could end with `FileNotFoundError` on a
  folder under `graphs/`: it looked into it just as the first one moved its new graph into place or cleared an old one.
