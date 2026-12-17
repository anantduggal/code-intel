---
name: model-fields
description: A data model's own fields, defaults, bases or decorators changed; check every reader and constructor in other files.
triggers:
  - {tags_any: [data-model], lines: any}
  - {fact: field-contract}
  - {fact: required-field}
views: [callers]
replaces: data-model  # the per-class checklist (#8) this skill supersedes in a routed review
version: 3
source: "our wording"
---
- A field removed, renamed or retyped: the graph finding `field-contract` lists its uses in other files. A use matched only by a distinctive name may be another object's: read it. Uses in this diff and serialised names are not on that list.
- A field the model now requires (added without a default, or its default taken away): the graph finding `required-field` lists the calls that build the class without it, by keyword or by position. Calls that spread `*args` or `**kwargs`, and classes with their own `__init__`, are not on that list: [callers] lists every construction the graph saw. For an ORM model, the same finding flags a new NOT NULL column with no default that no migration in this change adds.
- A changed default, or a field that became optional: code that relied on the old value, or on a value always being there.
- Names, aliases and enum values that are stored or sent to other services are a contract: renaming one breaks stored data and the services that read it.
