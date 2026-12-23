Fixed

- **`eval/retrieval/run.py` works after a normal build again.** It looked for the search indexes in `.code-intel` itself, but a
  build publishes them in `.code-intel/graphs/<revision>/`, so the command behind the published search numbers ended with
  `FileNotFoundError`. `eval/retrieval/fetch_repos.sh` kept an index that an old version had left there; now it builds its three
  projects at every call, so the numbers belong to the version that is measured.
