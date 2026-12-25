Fixed

- **A question no longer undoes the options of a build that ran beside it.** A command or an agent that asked while `code-intel build
  --exclude vendored/` ran could build over that graph right after it, with the options of the one before: the excluded files were back
  until the next build. A question looks at the graph again now when another build has published one.
