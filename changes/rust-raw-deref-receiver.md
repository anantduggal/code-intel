Fixed

- Rust caller reports no longer link a raw pointer call such as `p.is_null()` to a method on the value behind the pointer. An explicit `*p` still reaches that value.
