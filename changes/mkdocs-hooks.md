Fixed

- **`code-intel dead` no longer names the functions of a MkDocs hook file.** MkDocs calls `on_config`, `on_page_markdown` and the
  other events of the files that `hooks:` in `mkdocs.yml` lists; no code does, so they were listed as confirmed dead, and a site whose
  hooks are deleted builds without what they add. A function there that is no event is still listed, and so is one in a file that no
  settings name.
