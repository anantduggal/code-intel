Fixed

- **`code-intel build`, `callers`, `impact` and all the others work in any folder of the repository.** Typed below its top, `build` said
  that this is no git repository, and every question found no graph. Both take the repository's own now, as git's commands do, and a file
  that is typed is the one that lies there: `dead routes.py`, `impact ../cart.py`. The nearest `.code-intel.toml` or graph on the way up is
  the one that is meant. `--repo` and `--db` are taken as they are typed, and `build` and `setup` say it when they write further up.
