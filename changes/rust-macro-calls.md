Fixed

- **Rust callers now include macro invocations in modules, traits and impls.**
  The file points to the macro at the line that invokes it. A dependency exporting a macro
  with the same name no longer gets a call just because it is a dependency.
