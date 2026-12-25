Fixed

- **`Cart().log()` breaks for sure when `log` is gone from `Cart`, also where a class below still has one.** `diff-impact` and the comment on a
  pull request called the line unclear, so the check passed. An object that is made by the name of its class, on the spot or in a variable of
  the function, is of that class and of none below it: **will break**. A parameter `cart: Cart` stays unclear, since it may be of a class below.
