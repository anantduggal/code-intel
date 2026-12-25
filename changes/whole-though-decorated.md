Fixed

- **`code-intel impact` called the answer for a decorated TypeScript class whole, though a decorator of the project gets the class.** `@register class Orders {}`
  without `export` was told as "Whole: no other line of code ...", where the same class with `export` had the line of the decorator under what is handed on.
  Now both have it, and so have a class in a function and a field that holds a function, `@bound run = () => ...`.
