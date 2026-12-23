Fixed
- **A TypeScript or JavaScript variable that is set again stands for what it holds where it is read.** After `let x = new Shop();
  x = new Order()`, `x.save()` was linked to `Shop.save`, for certain; now it leads to `Order.save`. Where only some runs set it
  again, in a branch, a loop or a function that something else calls, both are possible links. A variable that is declared first
  and set later, `let app; app = new App()`, had no link and has one. Existing graphs are rebuilt once.
