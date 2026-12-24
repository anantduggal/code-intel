Fixed

- **"Who calls this, and where?" names every place in TypeScript and JavaScript.** The graph held one link from a function to another, with the line on
  which its first call starts. Each call, JSX tag and hook has a link of its own now, and the uses of a constant have one that holds them all, each with
  the line and column of the name that is written there. So `goods.price(2) + shipping.price(2, 3)` are two places on one line, and in a chain over
  several lines each call has the line of its name. A component that is both written as a tag and called keeps both, and a constant that is called and
  handed on (`run(); show(run)`) is named at both places. A constant says where its value uses another symbol (`const TOP = LIMIT + 1`). Existing
  graphs are rebuilt once.
  - **A constant that comes through a package entry whose source is only a guess is shown as possibly used,** as a call on that way already was.
