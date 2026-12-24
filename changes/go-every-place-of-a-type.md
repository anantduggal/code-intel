Fixed

- **Go: "where is this type used?" names every line.** A function that named `Order` in lines 12, 15 and 30 was told with line 12 alone, as if
  that were all. `callers`, `impact` and `context` name all of them now, and so they do for a value that is handed over as an interface in
  several places. Where one of these places is sure and the first is only possible, the answer is sure.
