Fixed

- **In the middle of an edit a Python file keeps its place in the answers.** While it had a syntax error, a question took all its
  functions out of the graph: `callers`, `impact` and `context` said that there was no such symbol, or no caller. Now the answers have
  the file as it was when Python could read it last, and name the line that cannot be read.
