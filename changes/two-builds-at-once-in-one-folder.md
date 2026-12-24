Fixed

- **Two agents that ask at the same moment both get their answer.** After an edit the second one could end with `FileNotFoundError` on a
  `.staging-...` folder: it looked for links through the graph folder just as the first one moved its new graph into place.
