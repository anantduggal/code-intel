Fixed

- **TypeScript: who names a type is one of its users.** `impact`, `callers` and `context` of an interface, a type alias, an enum or a class showed
  the files that import it and nobody else. Now each function, method, class, interface, alias and constant that names it is there, with the line
  and column of every place, also where it is written as `types.Item`, in the arguments of another type, after `extends` or `implements`, or in
  `typeof`. A type that a block declares for itself, and a type parameter, are not taken for one of the file. Existing graphs are rebuilt once.
