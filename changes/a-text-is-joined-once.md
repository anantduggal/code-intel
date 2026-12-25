Changed

- **A review reads a file once for a removed name, however many lines have it.** Since programs without a file ending are in the graph, it
  went through the whole file again for each line that it asked about. The answers are the same.
