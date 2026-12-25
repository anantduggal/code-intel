Fixed

- **`callers`, `impact` and `sites` know the lines where a type names itself.** In Go each header of a method names its type, `func (s *Shelf) Put()`, and the answer
  said of these lines that no link says what is meant there. They stand under "Inside itself" now, as a field of the type that it is in does, `next *Node`, in
  every language: nobody has to read them to find a user, and a rename has to edit them.
