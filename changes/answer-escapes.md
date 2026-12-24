Fixed

- `code-intel review` lost every issue of a model's answer that quotes a pattern such as `\d` or `\x1b` with a single
  backslash, which JSON does not allow, and stopped at one that quotes half of an emoji. Both are read now, also in the
  answer of the model that checks the issues.
