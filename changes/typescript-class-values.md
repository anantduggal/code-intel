Added

- **A class that is written as a value is a symbol, in TypeScript and JavaScript, and mixins are followed.** `const Shop = class {}`, `{ Shop: class {} }`,
  `export default class extends Base {}`, `static Inner = class {}` and a class that a function gives back had none, so nobody could ask for it, `callers`
  knew no call of its methods, and whoever changed `Base.open` was not told that it is overridden there. With `const walks = (Base) => class extends Base
  { walk() {} }` and `class Dog extends walks(Animal) {}` a Dog has the methods of both, through several mixins, too, and `impact` of a method of Animal
  names those that take its place. What a call gives the function is its base: one that several calls give is a possible one of each. Existing graphs are
  rebuilt once.
