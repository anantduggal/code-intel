Changed

- **An edit of `pyproject.toml`, `setup.py` or `setup.cfg` no longer builds the whole graph**, unless it changes how the project is
  installed: the import names that it declares, or the folders that its packages are in. A new version, dependency or script does
  not. Reviews do the same.
  - Your next build builds the graph once in full.
