Changed

- **The `feature_flag` tool is removed, and with it the feature flags in the graph** (`FeatureFlag` nodes, `GATES` and
  `SAME_FLAG` links). They knew one layout only: two flag files at fixed paths, with fixed names in them, and only with
  `--frontend`. In any other project they found nothing. To find what a flag touches, ask `search` for its key.
  A `CODE_INTEL_TOOLS` that names the tool beside others keeps working; where it is the only name, take the setting out.
  The `scope` value `cross`, which only flags had, is gone too: `query` finds nothing with it, and the other tools do not
  filter by it. It was the default of `api_surface`, which so never listed an endpoint unless it was asked with another
  scope. Now it lists them. Existing graphs are rebuilt once, by the next build or update. Until
  then, `check`, `docs` and `setup --grep-hook` stop at a graph with flags in it, and say to build again.
