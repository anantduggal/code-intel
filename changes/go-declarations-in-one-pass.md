Changed

- **A full build of a Go project does less work.** What a file declares was read with the bodies of all its functions, by a query for sixteen
  things of which five were used, and each signature two or three times; where the modules of a project are not on the machine, each file was
  parsed up to three times just to learn how packages are called. Now a body is read only if it declares a type, and the graph is the same.
  Also cured: the fields of a result that is written out are known for other modules, too. Of `func Rows() []struct {` in another module
  they were taken for the body of the function, so a method called on one of them had no link.
