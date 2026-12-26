Fixed

- **`review` and `pr` call it an error again when a class loses a method and the object is surely of that class, though a class below it still has the
  method.** Since #1007 such a line was only one that "may still use" it. It is an error where a call of the class makes the object, `Cart().pay()`, also when
  that stands in a field that another method uses, in the body of the class, at the top of the module or in a function that gives it; for `Cart.pay(cart)`; and
  for `cart = cart or Cart()`, which breaks for whoever gives none. What can be of the class below, a parameter `cart: Cart` or a field that is set twice, stays as it was.
