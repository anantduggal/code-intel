Fixed

- **Python: a function that imports a name itself uses that one.** With `from shop.b import price` at the top of the file and
  `from shop.a import price` in the function, its call led to `shop.b`, with certainty; and two functions that imported one name from two
  modules had no link. An object is followed out of such a function, too: what it returns and what it keeps in a field.
  Existing graphs are rebuilt once.
