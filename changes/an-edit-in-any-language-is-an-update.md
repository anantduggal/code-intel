Changed

- **An edit of a Go, Rust, Java, Kotlin, C or C++ file no longer builds the Python and TypeScript beside it again.**
  `code-intel build --incremental` built the whole graph after such an edit. Now it does all files of the edited language
  again (Java together with Kotlin, C with C++), and the other languages keep their part of the graph. After an edit of a file
  that these languages read, such as `go.mod`, `Cargo.toml` or a header, it does the same. So do reviews.
  - In a project all in one of these languages an edit takes as long as before.
  - Your next build builds the graph once in full.
