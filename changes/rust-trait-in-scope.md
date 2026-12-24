Added

- **Rust: a call of a project's own trait on another crate's value has a possible link.** With `use crate::RequestPartsExt;` the call
  `request.into_parts().0.extract()` had none, for nobody here can say what type `into_parts()` gives. Where one trait in scope has the
  method and no type of the project has one of that name, the call may be it.
