Fixed
- Two forms of valid TypeScript that the grammar rejects keep the symbols and calls around them: a generic call signature on
  a line of its own after a member without a semicolon, and `export type * from`. Other gaps of the grammar are as before.
  Existing graphs are rebuilt once.
