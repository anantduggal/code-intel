Fixed

- **Rust: a call on what a generic type gives leads to the right type, also behind an `Arc` or a `Box`.** A `Handle<Order>` that derefs to a
  `Registry<User>` was shown to give an `Order`, where it gives a `User`. And with `users: Arc<Registry<User>>` the call in
  `users.first().unwrap().rename()` had no link, nor had one on `Arc::clone(&users)`.
