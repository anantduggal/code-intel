Fixed

- **`code-intel review` no longer calls a right Python call broken because another call of that name is on its line.** In
  `goods.price(2) + shipping.price(2, 3)` a change to one `price` was held against both calls. Each link of a call in Python code now
  has the place of its own call, and the review looks up that one. The first build after the update reads the repository anew.
