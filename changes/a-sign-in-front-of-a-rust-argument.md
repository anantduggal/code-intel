Fixed

- **`diff-impact` answers when a Rust call has a sign in front of an argument.** After a change of the parameters of `price`, a call `price(-1)`, `price(!a)`
  or `price(*b)` ended the whole answer with an error. It is judged like any other call now.
