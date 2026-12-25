Added

- **Rust: who uses a constant.** `callers` of a `const`, a `static` or an associated constant said "No callers" and listed lines of text, and `impact`
  said "0 dependents". Now they name the functions, types, signatures and other constants that use it, each with its place: in an array's length, a
  pattern, a const argument, a format string (`"{LEN}"`), a macro. Who sets a `static mut` is told as well, and a call on a static that the function
  itself declares, `ONCE.get_or_init(f)`, has its link.
