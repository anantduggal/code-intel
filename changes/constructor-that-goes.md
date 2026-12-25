Fixed

- **A TypeScript class that loses its constructor names who gives it something.** `constructor(readonly n: number)` goes, another file still says
  `new Cart(1)`, and tsc stops there; `diff-impact` named nobody. It says "will break: `Cart`: it has no constructor any more" for `new Cart(1)`, for
  `super(1)` in a class below, and for who builds a class below that has none of its own. Where the constructor of a base answers now, the call
  has to fit that one. Who only names the type, calls a method or builds one with nothing is not in the list.
  - A class is not listed any more when only the constructor of a class below it changed.
