Fixed

- **Rust: a method that `unix.rs` and `windows.rs` each write for one type has its callers in both files.** The first file's had all the calls, those from inside the
  second file, too, and the second file's was told dead. A type that stands twice, once for each system, is
  one type to who reads and who sets its fields, and a use under a `cfg` leads only to the one that is built with it.
