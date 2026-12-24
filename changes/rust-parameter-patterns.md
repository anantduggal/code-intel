Fixed

- **Rust: what a handler takes apart in its parameters has its type.** In `async fn show(State(app): State<App>, Json(order): Json<Order>)`
  the calls `app.db()` and `order.total()` had no link: `callers` left every such handler out, and a method that only handlers call was
  told dead. `(key, app): (Key, App)` and `Pair { a, .. }: Pair` count as well. Through a type of another crate, such as `State`, a call
  is possible and not sure, for its field is not known.
