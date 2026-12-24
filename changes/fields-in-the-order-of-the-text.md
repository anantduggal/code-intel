Fixed

- **Python: a field stands where its class names it first.** When several methods set `self.total`, its line and its default were by chance
  those of any of them, and could be others after each build. Existing graphs are rebuilt once.
