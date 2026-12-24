Fixed

- **A question that builds the whole graph again brings every edit in.** In a project with Go, Rust or another language whose update takes
  longer than a question should wait, an edit there is told and left out. It was left out, too, where the question built the graph anew
  anyway: after a new version of code-intel, or after an edit of `.code-intel.toml`. And from then on each answer said that these files
  had changed since the graph was built.
