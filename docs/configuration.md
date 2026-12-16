# Configuration

code-intel works with no configuration. The command line covers one-off choices; `.code-intel.toml` at the
repository root holds the ones you want every build to use. The order is built-in defaults, then
`.code-intel.toml`, then command-line flags.

## `.code-intel.toml`

```toml
[[repos]]
name = "shop"          # optional; defaults to the folder name
path = "."             # relative to this file
exclude = ["shop/generated/"]

[exclude]              # every repository
patterns = ["vendor/", "**/migrations/**", "*_pb2.py"]

[include]              # if set, only matching paths are indexed
patterns = ["src/**", "tests/**"]

[languages]
disabled = ["go"]      # or: enabled = ["python"]
```

- `[exclude]` / `[include]` patterns: gitignore-style. `dir/` matches a folder, `**` matches any depth, and a
  bare glob matches file names. A repository's own `exclude` / `include` in `[[repos]]` add to the global ones.
- `[languages]`: `enabled` keeps only the listed plug-ins; `disabled` drops some. Ids come from
  `code-intel languages`.
- `build` indexes one repository today; several `[[repos]]` are rejected with a clear error until multi-repo
  builds land. A second (frontend) repository is passed with `--frontend`.
- Unknown keys are warnings, not errors, so a file written for a newer version still loads.

Pass another file with `code-intel build --config PATH`.

## Command-line equivalents

| Flag | Same as |
|---|---|
| `--exclude PATTERN` (repeatable), `--exclude-file FILE` | `[exclude] patterns` |
| `--no-language ID` (repeatable) | `[languages] disabled` |

## Dead-code allowlist

Symbols that are alive through something the graph cannot see (a plug-in loader, a string lookup) go in
`pyproject.toml`:

```toml
[tool.code-intel.dead-code]
ignore-names = ["handle_*", "Plugin*"]
ignore-decorators = ["@registry.register"]
```

Without that table, `[tool.vulture]`'s `ignore_names` and `ignore_decorators` are used, so an existing vulture
allowlist works as is.

## Environment variables

All optional; the core install needs none of them.

| Variable | Used for |
|---|---|
| `CODE_INTEL_TOKEN` | the bearer token `code-intel serve` requires (same as `--token`) |
| `CODE_INTEL_DB`, `CODE_INTEL_REPO` | the graph and the repository the server uses, when `--db` / `--repo` are not given ([Pointing the server at a graph](serve-config.md)) |
| `CODE_INTEL_EMBED_MODEL`, `CODE_INTEL_MODEL_DIR`, `CODE_INTEL_MODEL_DOWNLOAD`, `CODE_INTEL_EMBED_THREADS` | semantic search with a local model: which model (`off` turns it off), where its files live, whether `build` may download one, threads ([Local embeddings](local-embeddings.md)) |
| `GCP_CREDENTIALS_JSON` | semantic search with Gemini embeddings instead (`embeddings` extra) |
| `ANTHROPIC_API_KEY` | `code-intel synthesize` (`synthesis` extra) |
| `PINECONE_API_KEY` | the intent and feature-doc vector store (`intent` extra) |
| `LINEAR_API_KEY`, `NOTION_TOKEN` | intent enrichment from issue trackers and design docs (`build --enrich`) |
