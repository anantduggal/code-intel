Fixed

- **`diff-impact` and the pull request comment count a call that stands at the top of a file.** When a parameter of `price` or of the constructor
  of `Cart` changes, `price(1)`, `cart = Cart(1)` and a test in `it("...", () => { ... })` are told with their file and line under "may not fit".
  Before, such a file was left out as one that only imports the function, unless its call surely breaks, so the answer could be "0 affected".
  A file that only imports it, or only hands it on (`export default price`), is still no user, and `export const three = price(3)` is one user,
  not two. A function whose decorator or default value no longer fits, `@retry(3)`, is told by its name under "will break", with the reason.
