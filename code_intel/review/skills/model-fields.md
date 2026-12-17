---
name: model-fields
description: A data model's own fields, defaults, bases or decorators changed; check every reader and constructor in other files.
triggers:
  - {tags_any: [data-model], lines: any}
  - {fact: field-contract}
views: [callers]
replaces: data-model  # the per-class checklist (#8) this skill supersedes in a routed review
version: 2
source: "our wording"
---
- A field removed, renamed or retyped: the graph finding `field-contract` lists its uses in other files. A use matched only by a distinctive name may be another object's: read it. Uses in this diff and serialised names are not on that list.
- A new field without a default: every place that constructs the class must now pass it. [callers] lists the constructions the graph saw.
- A changed default, or a field that became optional: code that relied on the old value, or on a value always being there.
- Names, aliases and enum values that are stored or sent to other services are a contract: renaming one breaks stored data and the services that read it.
