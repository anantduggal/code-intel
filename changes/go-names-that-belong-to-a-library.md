Fixed

- **Go: `callers` no longer asks you to read the lines where a library has the same name.** For a method `Context.Header` it listed every
  `req.Header` and `w.Header()` as a line that no link explains. Now it says whose name it is: "Not it: 123 net/http.Request.Header".
