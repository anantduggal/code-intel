Fixed

- A review compared the type of a field by how it is written. A field that went from a project's own `List` to `list`, from one
  of the project's classes to another of the same name (`from shop.a import Status` to `from shop.b import Status`), or from one
  of its classes to a library's or back, looked unchanged, and `import typing as tp` made the same type look new. The type is
  now looked up through the imports of its own module.
