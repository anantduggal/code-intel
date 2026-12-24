Fixed

- **Rust checks which conversion accepts the input.** A conversion from `()` no longer gets calls
  that pass a string. Unresolved generic arguments no longer make the first implementation win.
  Under `where Parcel: Rate<Box<S>>`, `make().rate(s)` and `self.parcel.rate(s)` link to the trait's
  method, no longer to the one implementation for `Box<u32>`.
