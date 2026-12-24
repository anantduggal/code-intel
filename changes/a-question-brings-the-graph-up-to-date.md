Changed

- **An answer on the command line is for the code as it is now.** `callers`, `impact`, `prepush` and every other question compare the
  graph with your files first, saved or committed, and update it when they differ. They answered from the last build before, with
  a note at most. A project without a graph gets its first one at the first question, in `~/.cache/code-intel`. This holds for several `[[repos]]` too.
  - It waits for edits in Python, TypeScript and JavaScript. After an edit in Go, Rust, Java, Kotlin, C or C++, where an update takes
    long, it answers from the last build as before and names the changed file; `code-intel build --incremental` brings it in. With
    several `[[repos]]` it does so for all of them as soon as one has such a language.
  - `build --wait` waits for a build that runs, instead of ending with exit code 3. A build keeps its options beside the graph.
  - `plan --json` has no `staleness` any more, as there is nothing to say there.
