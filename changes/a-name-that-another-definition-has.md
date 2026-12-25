Fixed

- **A review no longer names a line that uses another definition of the same name.** A class lost its method `createMiddleware`, and each call of the
  function `createMiddleware` beside it was told as a use that will fail. A line that the graph of the old side already leads to another definition
  is no lost use.
