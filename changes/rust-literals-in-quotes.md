Fixed

- Rust: `b"GET"` is read as the bytes that it is, and no more as a text. `Method::from(b"GET")` was linked, for certain, to `From<&str>` where the
  type also has a `From<&[u8; N]>`. In the same way `c"GET"` is a `&CStr`, and `list[1..]` is a part of the list and none of its elements.
