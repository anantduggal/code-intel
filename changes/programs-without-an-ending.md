Added

- **A Python program without a file ending is in the graph.** A command such as `bin/ship` that begins with `#!/usr/bin/env python3` was left out: nobody called
  its functions, and a review did not see an edit of it. Its first line now says what it is written in, also with `uv run --script`, `python3.12` or `pypy3`.
  - A Python file that is loaded by its path is linked, with or without an ending: `runpy.run_path`, `SourceFileLoader` and
    `spec_from_file_location`, where the text says the path. Tests of such a program are its callers now. Existing graphs are rebuilt once.
