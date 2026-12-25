Fixed

- **Rust: `Arc::new(..)` is not a call of a method that the project has for `Arc`.** Where a trait of the project gives a type of another crate a method
  that this type has itself, Rust runs the type's own. In sccache each of 184 `Arc::new(..)` was among the callers of
  `<Arc as CommandCreatorSync>::new`, for certain. What std's types have comes from a list that is written from the toolchain. What another crate's
  types have is read from its source where cargo has it on this machine. Where it is not there, such a link is a possible one.
