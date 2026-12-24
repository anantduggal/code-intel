Fixed

- **A review no longer calls a function gone that moved and that its old file still gives** (`export { price } from './prices'`,
  `export * from`, an index file, `module.exports`, an alias such as `@/`, and `pub use` in Rust). Each use of it was reported as an
  error, though nothing fails. A use that finds nothing any more is told as before.
