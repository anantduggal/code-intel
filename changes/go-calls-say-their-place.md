Added

- **Go: each link of a call knows its own call.** Beside the line of the whole call, a link says where the called name begins
  (`call_at`: its line, and the characters before it there). So `goods.price(2) + shipping.price(2, 3)`, or the steps of a chain over several
  lines, are told apart. A link whose name does not stand in the text has none.
