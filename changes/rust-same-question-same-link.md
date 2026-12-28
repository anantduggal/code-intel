Fixed

- **Rust: a name that is another type under another `cfg` leads to each of them.** Of `type Job = ..;`, `use other::Job;` and `struct Job`, each under a `cfg`
  of its own, the first type alone was seen: calls to the others had no link, their methods could look unused, and a method could be taken for one of the wrong
  type. The same call now has the same links in each file, too, whichever was read first. Each stored graph is built once more.
