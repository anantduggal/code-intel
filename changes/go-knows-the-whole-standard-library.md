Fixed

- **Go: what each exported function, field and variable of the standard library gives is known.** Of `httptest.NewRecorder()` or the fields
  of an `http.Response` the build knew only that they exist, so a call further on, as in `w.Result().Body.Close()`, had no link.
