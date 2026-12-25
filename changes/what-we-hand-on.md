Security

- **What you hide from git is left out where code-intel hands something on.** You can edit a file and tell git not to see the edit (`git
  update-index --skip-worktree` or `--assume-unchanged`), a password for example. The graph has that edit, for you and your own agent. These
  took it from there and handed it on: the pages of `code-intel docs` (docstrings, names of functions, counts of callers), the report of
  `code-intel pr` (names and lines of functions that call what changed), what `code-intel synthesize` asks a model, the comments and the names
  of functions that `build --enrich` uploads to Pinecone, the texts of all symbols that a build sends to Google when `GCP_CREDENTIALS_JSON` or
  `GOOGLE_CREDENTIALS_JSON` is set, and `code-intel serve` for other machines (`--host`, `--allowed-host`). `docs` and `pr` did so in plain
  use, the others with a key or such an option. Now they work from git's version of the file, on a second graph that is made for that run. A
  build with `--enrich` also takes back the comments of such an edit that it uploaded before, and `docs` drops an old summary of a page that
  covers such a file.
  One way is still open: beside a language whose update takes long (Rust, for example) a question can take a hidden change of a settings file such
  as `pyproject.toml` into the graph without a note of it, and then the name of a script in it, say, is still handed on.
  If a password stood in such an edit: change it, run `code-intel docs` again, and look through the pages, reports and summaries that you have
  already committed or posted. Nothing can take those back for you.
