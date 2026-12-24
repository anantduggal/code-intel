Changed

- **You edit Go, and the next answer has it.** A question on the command line, in the explorer or from an agent now waits for the update after a Go edit, as it
  does for Python, TypeScript and JavaScript. Before, it answered from the last build and named the file that had changed. The update takes
  about as long as in these languages: under a second for gin, two for caddy, three to five for GitHub's CLI (18,700 symbols).
