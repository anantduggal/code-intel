Added

- **Calls between Go and C have links.** Where a Go file has `import "C"`, `C.price(n)` now leads to the C function, also one in the comment
  above the import, in a header or in a C++ file, and C code leads to the Go function that it calls by `//export`. Before, `callers` of
  such a function named nobody, and `code-intel dead` listed it. C code of other modules in `vendor/` is left out now, as Go code there is.
  - Your next build builds the graph once in full.
