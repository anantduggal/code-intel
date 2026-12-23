Fixed

- **Dead code: "dead" is said only where there can be no use that the repository does not show.** A function under `@nox.session`, a method
  that Python itself calls, Sphinx's `conf.py` and the public methods of Flask were called dead with confidence 1.0. They are alive now, or
  suspected with the reason. Existing graphs are rebuilt once.
