Changed

- **For contributors: the type check knows that a TypeScript function may be unknown.** The lists of functions in
  `pipeline/languages/ts_calls.py` say in their type that a function may be None, so code that reads one without asking for None is an error.
  Where it is handed on as `Any`, the check does not see it. A build ended at a place that did not ask.
