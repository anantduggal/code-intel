Added

- **`code-intel review` tells the model who asks for a setting that the change moves to another file.** Code that asks for one before that file is read finds no
  value: `conf.getint("worker", "POOL_SIZE")` without a fallback fails then. All such lines are one point to answer, those without a fallback first, also where the
  code writes the name in capitals and the file does not.
