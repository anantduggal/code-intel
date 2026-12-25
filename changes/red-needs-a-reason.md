Changed

- **"Will break" is said only where something breaks, with the reason.** You change the inside of a function, and `diff-impact`, the pull
  request report, the MCP tool and the explorer marked everybody who calls it "will break". They look at what became of the
  declaration now, and read each call as it stands after the change:
  - only the body changed, or the call fits as before: callers **use it directly** and may behave differently;
  - a name that is gone or cannot be seen any more, a call that Python, Go, TypeScript, Rust or Java refuses now (`missing required
    argument 'currency'`, `it takes 2 arguments now, and this gives 1`), a line that sets a property whose setter is gone: **will break**;
  - a base class that goes takes its members along: `cart.log()` **will break** where `class Cart(Log)` became `class Cart` (Python).
    Who else uses such a class **may not fit**, and the check does not pass that. Where a class of Python loses a method or a
    constructor of its own, the call is read against the one of its base, or the one that `@dataclass` makes, and so is a call that
    builds a class below it;
  - a type, the result, a decorator, an `async`, or a call that nobody can read (`price(*row)`): **may not fit**, with what changed;
  - a caller that the same diff edits is told when its call was forgotten, and so is a call outside every function, in a script or a
    test: the report left those out;
  - an interface asks for one method more: who implements it in TypeScript or Rust and does not have it is told, and in Go the line that
    hands over a type without it;
  - in Java a call that gives another number of arguments than the method takes keeps its link: it was gone from every answer;
  - `--fail-on will-break-outside` no longer fails for a changed body. It fails for what will break, and where the parameters are different
    and nobody can tell that a call fits (a React component, C and C++, `price(*row)`, another type), and names how many more may not fit;
  - `impact` says who uses a symbol directly, and of nobody that they break: it does not know what you will change. In `--json` these
    rows are under `uses_it`; `will_break` is still there, and empty.
