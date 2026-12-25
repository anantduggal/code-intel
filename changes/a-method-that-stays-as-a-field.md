Fixed

- **A method that a class still gives by a field is not told as gone.** After `createMiddleware = this.defineMiddleware`, the old name kept for its callers,
  a review said that each call of `factory.createMiddleware()` will fail. The same in Python for `create = define`. The other
  method has to be declared as the old one was, and the field may not be more private.
