Fixed

- **Two questions at the same moment both get their answer.** After an edit, one question brings the graph up to date while another one may
  write its note beside it. The first could then end with `FileNotFoundError: .../seen.json...` and no answer.
