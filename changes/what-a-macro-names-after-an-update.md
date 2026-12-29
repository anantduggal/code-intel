Fixed

- **Rust: an update keeps what the rules of your macros name.** After `code-intel build --incremental` the link from a macro to a constant in its rules was gone
  as soon as you changed a function beside that macro, and a constant or a type that you added later was not found for a macro that already named it. Only a
  whole build had these links. They are there after an update now; a graph that you have is built once anew.
