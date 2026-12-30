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

- `[review] most_lines` (default 2,000): how many changed lines one review by Codex reads; above that it says what it did not read
  ([review](review.md)).
- `[exclude]` / `[include]` patterns: gitignore-style. `dir/` matches a folder, `**` matches any depth, and a
  bare glob matches file names. A repository's own `exclude` / `include` in `[[repos]]` add to the global ones.
- Files that git ignores are not read, also when a symbolic link leads to one, and neither is anything outside the
  repository. The exception is project settings that a tool may generate, such as a `tsconfig.json` or a `Makefile`:
  they are read for import paths and build targets.
- `[languages]`: `enabled` keeps only the listed plug-ins; `disabled` drops some. Ids come from
  `code-intel languages`.
- Unknown keys are warnings, not errors, so a file written for a newer version still loads.

Pass another file with `code-intel build --config PATH`.

## Languages

`build --repo R` builds every language R holds that a plug-in reads (`code-intel languages`): Python, Go, Rust,
Java and TypeScript/JavaScript, each file at its own path in R (`src/cart.ts:addToCart:Function`). A language left
out by `[languages]` or `--no-language` is not built.

- `--frontend PATH` is deprecated. It still builds PATH's TypeScript/JavaScript under `frontend/` beside `--repo`,
  as before, and prints a warning. For a frontend in another repository, list both as `[[repos]]` (below).
- `--incremental` reads changed Python and TypeScript/JavaScript files again, and those that depend on them. After a change
  of a Go, Rust, Java, Kotlin, C or C++ file, or of one that these languages read (`go.mod`, `Cargo.toml`, a header), it does
  all files of that language again (Java together with Kotlin, C with C++) and leaves every other language as it is. Of Go it reads all
  declarations again, and follows the calls only in files where they can lead elsewhere now ([how](go.md#what-an-update-does)). After a change of `tsconfig.json`, `package.json` or `pnpm-workspace.yaml` it reads the files again of
  which an import leads elsewhere now. After a change of `pyproject.toml`, `setup.py` or `setup.cfg` it rebuilds in full only
  when the project is installed in another way: other import names, or other folders for its packages.
- `--incremental` with other languages than the last build, by `[languages]` or `--no-language`, builds everything again.
- A repository that tracks any TS/JS gets it built, so a Python project's bundled or static `.js` files join its
  graph too. Leave them out with an `exclude` pattern.
  ([decision 0053](decisions/0053-ts-js-at-its-real-paths.md))

## Another checkout of the same repository

Ask a question in a new clone or worktree, or run `code-intel build --incremental`. If you have built the same
project here with matching settings, code-intel can start from that build. You can leave the original graph in
place. Each checkout gets its own revision, with its own source paths and Git history. The first question checks
local edits in every language, including uncommitted changes.

If you move the project with its Git folder, code-intel checks its own build records there first. Your saved
settings, including exclusions, travel with the project even when your home directory changes.

The build saves the location and file digests of a published revision in your private cache under
`$XDG_CACHE_HOME/code-intel/builds` (normally `~/.cache/code-intel/builds`). The Git folder and remote help find
candidates. The new checkout verifies the copied files against the private record before opening them. If the
original build is unavailable or the settings differ, code-intel can build from the new checkout alone.

## Several repositories

List each repository as its own `[[repos]]` entry, and `build` puts them all in one graph:

```toml
[[repos]]
name = "api"
path = "../api"            # relative to this file; a sub-folder of a git repository works too
languages = ["python"]     # default ["auto"]: every plug-in, TypeScript/JavaScript included

[[repos]]
name = "web"
path = "../web"
mount = "web/"             # graph path prefix; default "<name>/"
```

```bash
code-intel build --repo FOLDER_WITH_THE_TOML --db graph/graph.db
```

- Each repository is built on its own, exactly as a single-repository build would be, then placed under its
  mount. A file's graph path is `<mount><path in its repository>`, TypeScript/JavaScript included (there is no
  `frontend/` segment), so `web/src/cart.ts:addToCart:Function` is an id.
- Each node's `repo` (the database column, and `metadata.repo`) is its repository's name. Ids that two repositories
  share, such as an HTTP endpoint (`endpoint:…`) or an external package (`<external>:…`), become one node marked
  `shared`. An external name two languages both use (`os` in Python and in Go) is one node too, for now.
- A request of TypeScript code links to its route in any repository ([how](frameworks.md#api-calls-across-the-stack)).
- Communities and processes are computed once, over the whole graph.
- `workspace.json` next to the database lists every repository with its root and mount.
- Each repository must be inside a git work tree. `[frameworks]` settings come from each repository's own
  `.code-intel.toml`.
- Limits today: `--incremental` runs a full build, `--frontend` is refused (add the
  frontend as another `[[repos]]` entry), and `--enrich` is skipped. Commands that read source files or run git
  (the explorer, module docs, `detect_changes`, `review`, `pr`) and the MCP `scope` filter (`fe` / `be`)
  still assume one repository. One repository in the file, or none, builds exactly as before.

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
| `CODE_INTEL_CHECKER` | `1` lets a build ask the type checker of a language which definition each name leads to. To try out, off by default: Python, with `pyrefly==1.5.3` installed beside code-intel ([why](decisions/0165-a-type-checker-says-which-definition-a-name-leads-to.md)) |
| `CODE_INTEL_DECIDER` | the command of `code-intel review --decider` for every review: a small model of yours by which issues are left out that the author of the change has spoken of already ([review](review.md#leaving-out-what-the-author-has-said)) |
| `CODE_INTEL_EMBED_MODEL`, `CODE_INTEL_MODEL_DIR`, `CODE_INTEL_MODEL_DOWNLOAD`, `CODE_INTEL_EMBED_THREADS` | semantic search with a local model: which model (`off` turns it off), where its files live, whether `build` may download one, threads ([Local embeddings](local-embeddings.md)) |
| `GCP_CREDENTIALS_JSON` | semantic search with Gemini embeddings instead (`embeddings` extra) |
| `ANTHROPIC_API_KEY` | `code-intel synthesize` (`synthesis` extra) |
| `PINECONE_API_KEY` | the intent and feature-doc vector store (`intent` extra) |
| `LINEAR_API_KEY`, `NOTION_TOKEN` | intent enrichment from issue trackers and design docs (`build --enrich`) |
