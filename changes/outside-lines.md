Fixed

- **A review of a TypeScript, Go or Rust change also shows the model who uses what changed.** `code-intel review` puts lines from
  outside the change beside it, so that the model can check the callers. It did so for Python alone, and there it showed the first
  forty lines by the alphabet: often imports, or those of a name that stands everywhere. Now every language that code-intel reads has
  them. A changed function, class or type is shown with every line that names it, whole, but for comments and imports; those that take
  the least room come first. For one that there is no room for, the model is told on how many lines it stands.
