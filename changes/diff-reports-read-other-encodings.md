Fixed

- **`diff-impact`, `pr`, and `prepush` read diffs that contain text in other encodings.** They also keep the line numbers Git reports when a changed line contains a carriage return or a Unicode line separator.
