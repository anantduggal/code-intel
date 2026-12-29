Changed

- `code-intel build` no longer looks through all functions of a block again each time it asks what one of them gives
  back. A TypeScript or JavaScript file with very many functions in one block takes less work where the code uses what
  they give back, in a variable or by a call on it.
