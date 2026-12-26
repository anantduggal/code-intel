Changed

- **`code-intel build --incremental` needs less processor time after a small change, and other commands end sooner.** In four open projects
  (rich, hono, cli/cli, tokio; one ordinary commit each) such an update took 3 to 11 % less, with the same graph. When the graph was stored, Python
  went through everything in memory once more, for objects that hold each other, and again when the program ended. A process that ends with
  the command does without that. One that goes on, as a server does, still makes that search and gets its memory back. In rich,
  `dead` went from 0.41 to 0.36 seconds of processor time, and what a second review of the same commit does before it asks the model from
  0.91 to 0.69; `impact` stayed as it was.
