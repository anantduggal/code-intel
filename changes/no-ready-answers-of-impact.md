Changed

- **An update no longer works out answers that nobody asked for.** Each build and each update wrote a file with the finished `impact` answers for
  up to eight symbols, made of every link of the project. The server holds the graph in memory and works such an answer out in milliseconds, so the
  file is gone; an old one is not carried into the next update.
