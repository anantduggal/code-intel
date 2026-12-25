Fixed

- **Python: a build no longer slows down with the square of the ways in which a name is set.** `y = make1()` in one branch, `y = make2()` in the next, and so on, then `y.go()`: all of these were followed again
  for each class that one of them gives, so twice as many ways took four times the work; now they take twice. SymPy builds in 96 seconds of the processor instead of 371, with the same links.
