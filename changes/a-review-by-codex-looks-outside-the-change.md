Changed

- **`code-intel review` with Codex looks for what your change breaks elsewhere.** It read the change and opened files by itself, without the
  code graph. Now a model gets the pull request alone first: the author's text, the diff and the changed files. Then it gets what the graph knows of the
  change, with a list of what no longer fits, asks it for whatever else it needs, and names the line that breaks and the way that leads there. A point of
  the first step goes only by a line of the project that shows it does not hold. It reads a large pull request in parts, side by side, each with files that
  belong together. The first step does not wait for the graph and stands without it, also
  where the graph takes longer than 120 seconds. Both sides of the change are built as graphs and kept in `.code-intel`; `--quick` builds none.
  What was wrong before your change stands apart. What you did on purpose is left out where the pull request says so itself, in its text, a comment or
  the docs, but no issue of the grade high, no security hole, no secret that gets out and no lost data; with `--fail-on` it still counts. At most 2,000
  changed lines are read (`[review] most_lines` in `.code-intel.toml`), and what was not read is named. `gpt-6.2-sol` is asked, or `gpt-6.3-astra`
  where codex does not list that model for your account. When your change writes again what the project has already, `review` suggests sharing it: that is
  no issue, and no gate counts it. And `review` and `pr` call it an error again when a class loses a method and the object is surely of that class
  (`Cart().pay()`), though a class below it still has the method. And an answer of the model that lacks a closing
  bracket, or is cut off, gives its finished points: it ended the review with an error.
