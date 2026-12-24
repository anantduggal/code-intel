Fixed

- **A TypeScript or JavaScript call on a value whose type nobody wrote is linked.** Before, these had no link:
  - what a function gives back: after `function open() { const bill = new Bill(); return bill }`, `open().pay()`, and chains such as
    `new Cart().add(1).add(2).total()` where `add` returns `this`, which is what it is called on;
  - the items of a list: `const shops = []; shops.push(new Shop())`, then `shops.forEach((shop) => shop.save())`, and `[first, second].map((s) => s.save())`;
  - what a callback gets: `load().then((shop) => shop.save())`, `shops.forEach(({ item }) => item.sell())`;
  - a function in a table, or one that is assigned, whose parameters have their types from the place it stands in: `Record<string, (r: Run) => void>`.
  Where several values can be there, each is a possible call, as after `load().catch(() => new Other())` or where `open = () => new Other()` is set again. So is a call on what a JavaScript list holds, where that list has a second name, is
  exported or is handed on and others may put more into it, and `save` for a parameter `run: typeof save`, which takes any function like it.
  Existing graphs are rebuilt once.
