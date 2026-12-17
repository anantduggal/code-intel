---
name: model-fields
description: A data model's own fields, defaults, bases or decorators changed; check every reader and constructor in other files.
triggers:
  - {tags_any: [data-model], lines: any}
  - {fact: field-contract}
views: [fields, callers]
replaces: data-model  # the per-class checklist (#8) this skill supersedes in a routed review
version: 1
source: "our wording"
---
- A field removed, renamed or retyped: every reader in [fields] (`.field`, `["field"]`, `field=` when constructing, serialised names) must change with it.
- A new field without a default: every place in [callers] that constructs the class must now pass it.
- A changed default, or a field that became optional: code that relied on the old value, or on a value always being there.
- Names, aliases and enum values that are stored or sent to other services are a contract: renaming one breaks stored data and the services that read it.
