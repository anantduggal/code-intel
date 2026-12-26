Fixed

- **Rust: who uses a value that stands in another crate's wrapper.** With `context: web::Data<App>`, `State<App>` or a static `Lazy<App>`, what is
  called on it had no link, so `callers` could say "0 callers" of a method that every handler uses. Such a call, a field of the value and what goes on
  from there are named now, as possible (0.6): nobody reads the other crate, and it can have a method of that name itself.
