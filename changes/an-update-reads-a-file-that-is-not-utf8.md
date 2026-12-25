Fixed

- **A review no longer ends on a Python file that is not UTF-8.** Where a change brings a field that no class had so far, its name is looked up in the
  other files, and the first one in another encoding, Latin-1 for example, ended `code-intel review` with `UnicodeDecodeError`. An incremental build
  said "Incremental build failed" there and built the whole graph anew. Such a file is read like everywhere else now: what is no UTF-8 is replaced.
  New since 24 December, with the links to fields.
