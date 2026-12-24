Added

- **`context` gives an agent the code of a symbol, and answers for several names at once.** It gave the signature and the callers, so
  the agent opened the file next. Now the whole definition stands in the answer, with its line numbers, its decorators and the comment
  on it, as the file is at that moment, also when it was edited after the last build. Of a long one the answer has the first 12,000
  characters and says where the others are; `include=["code"]` gives five times as much. `context("total, Cart.add")` asks for two.
  Beside a syntax error a function is shown whole or not at all: then the answer names the line that cannot be read.
