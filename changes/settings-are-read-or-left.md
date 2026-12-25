Fixed

- **In a project with Rust, C or another language whose update takes long, an answer follows your settings files.** A question beside such a
  language left an edit of `pyproject.toml` or a workflow to the next build, and yet looked for unused code by the edited
  file. A function that you had named there stayed "alive" after you took the name back, and `build --incremental` did not see it. Now the
  question takes such an edit in, as it does in a project of Python and TypeScript alone. Where an edit needs a build of the whole graph
  (it moves imports, or it is a `Cargo.toml`), the answer has all of that file as it was before, and says so. This also closes the way,
  named as open before, by which a change of such a file that you hide from git could reach `code-intel serve` for other machines.
