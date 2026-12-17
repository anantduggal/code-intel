---
name: config-keys
description: Code that reads configuration changed, or a config file did; check where each key is set, read and documented.
triggers:
  - {added_any: [config-reader]}
  - {removed_any: [config-reader]}
  - {path_kind: config}
  - {fact: config-key}
views: []
replaces: config  # the per-class checklist (#8) this skill supersedes in a routed review
version: 2
source: "our wording"
---
- A key read under a new name, or a new key with no default: every environment that runs this code must now set it. The graph finding `config-key` lists where else the key is defined, set or read, with each default.
- A changed default changes behaviour in every environment that does not set the key.
- Values from the environment are strings: `"false"` is truthy, and numbers must be parsed.
- The same key spelled differently where it is read and where it is set.
- A secret read from a new place, logged, or given a default in code.
