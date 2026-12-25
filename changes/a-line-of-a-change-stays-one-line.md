Fixed

- **Text in a change can no longer leave its line in the question of `code-intel review`.** A carriage return inside of a changed line was read as the end
  of the line, so what came after it stood at the left edge of the diff, where a model takes it for something else than changed text; and three backticks in a
  Markdown file ended the block that the diff stands in. A lone carriage return is shown as `␍` now, and the block has a longer fence where the change has one.
  Lines are counted as git counts them, also in a file with a form feed or another rare line separator: the review named the wrong line there.
