Changed

- **`code-intel pr` and `code-intel prepush` can reuse the report's graph for review.** When the graph matches the commit or open edits
  under review, the checks can use it without applying the change again. For edits that wait for a build, such as Rust changes, the checks
  can reuse the graph once the build includes them.
