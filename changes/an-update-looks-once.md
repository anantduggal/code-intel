Changed

- **An update looks at each file less often.** It compared the files with every graph that is kept, up to three, and then once more, and read
  each graph's list of thousands of files for it. Now the older graphs are ruled out by one value beside them, and one look serves the rest.
  A question that finds nothing changed reads that list once where it read it twice, and a server not again until there is a new graph.
  - `code-intel status` no longer has the line `layer2`: it said `complete` of every graph.
