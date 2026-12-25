Fixed

- **A call in the computed name of a method has its caller.** `class Shop { [key("open")]() {} }` and the same in an object: nobody called `key`.
  A test found it that puts every kind of TypeScript and JavaScript into every other one, and holds that the build ends and each call has a caller.
  Existing graphs are rebuilt once.
