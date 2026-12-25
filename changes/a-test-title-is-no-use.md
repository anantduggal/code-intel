Fixed

- **The title of a test is no line that may use the function.** In TypeScript and JavaScript `impact` and `callers` listed `describe("price", ...)`
  among the lines that may use `price`, so the answer was not whole. The first text of `describe`, `it`, `test` and what else a test runner names its
  tests by is now counted with the words in comments, `test.describe`, `it.skip`, `it.each(...)` and a `test` made with Playwright's `extend` as well. A
  function of the project that is only called `it` is none of these, and any other text, `vi.spyOn(shop, "price")`, is listed as before.
