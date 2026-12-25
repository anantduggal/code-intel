Fixed

- **A line where a field is only possibly read or set says so, in every answer.** `const a = price.amount` and `either.amount`, with `either: Price | Cost`,
  in one function are one link, which is as sure as its surest line. For TypeScript, `callers`, `impact` and `diff-impact` showed both lines as sure, and for
  Python `diff-impact` did. The second line is marked as uncertain now. Existing graphs are rebuilt once.
