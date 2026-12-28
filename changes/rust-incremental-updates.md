Changed

- **Rust graph updates reuse declarations and calls from unaffected files.** An edit follows the calls that could depend on what changed, including calls whose target was previously missing. The first build takes longer because it saves the declarations and lookups that later edits can reuse.
