Fixed

- **Rust: a call in the value of a `json!` map has its link.** `json!({"token": tokens.access(), "date": format_date(&day)})` had none,
  so `callers` and `impact` left the place out, and a function that is called only there could be told dead. It holds for every macro
  that is given `key: value` or `key => value`, also with a `match`, a closure or a map as a value.
