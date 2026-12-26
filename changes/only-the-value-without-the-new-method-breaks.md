Fixed

- **A review blames only the Go values that lack the method which an interface asks for now.** In `[]Rule{Size{}, Color{}, Weight{}}` with one of them forgotten, each of the three lines was
  called a break, with the name of the forgotten type.
