# Rust support

`code-intel build` indexes Rust (`.rs`) files by default with the built-in `rust` plug-in (tree-sitter-rust, MIT).
`code-intel languages` shows its maturity. Turn it off with `--no-language rust`.

## What is indexed

| Level | Graph content |
|---|---|
| L1 symbols | One File node per `.rs` file. Functions, methods (inherent `Type.m`, trait impls `<Type as Trait>.m`), trait members, structs, unions, enums, traits, type aliases, consts, statics, `macro_rules!` (`name!`), extern fns, and the functions that test-generating macros expand to (`rgtest!(name, ..)` → `fn name`). Each has line spans, docs, attributes, `cfg` gates and `is_test`. DEFINES edges run from a type to its methods, even when the `impl` sits in another module. |
| L2 imports | IMPORTS from a file to the file that defines each item it `use`s, with `pub use` re-exports followed to the definition. One ExternalModule node per external crate (`std`, `serde`, ...). |

Qualified names are Rust paths with the crate name: `mini_redis::db::Db::get`, `<Frame as fmt::Display>::fmt`.

## How the crate and module structure is found

- **Crates come from `Cargo.toml`.** That covers workspace members, the lib, bins (`src/main.rs`, `src/bin/*`,
  `[[bin]]`), tests, examples, benches and build scripts. Dependencies are read by package name, with
  `package = "..."` renames and `workspace = true`.
- **Modules follow `mod` declarations as rustc does:** `x.rs`, `x/mod.rs`, non-mod-rs directories, `#[path]` and
  inline `mod x { }`. Directories are not used. A file that no `mod` reaches still gets a module derived from its
  path, and is marked `orphan`.
- **Paths resolve over that tree:** `crate`, `self`, `super`, items, child modules, `use` bindings, globs, enum
  variants, then the crate's Cargo dependencies and `std`/`core`/`alloc`. Types and values are separate
  namespaces, so `search::run` names the module `search` even next to a `fn search`.

## What to expect

Measured against rust-analyzer's SCIP index, built with full cargo metadata. Run
`python -m eval.scip_oracle --index <scip> --repo <repo> --graph <graph dir>`.

| Repository | Definitions recall / precision | Imports recall / precision |
|---|---|---|
| ripgrep 15.2.0 (100 files, 53k lines) | 0.9995 / 0.9995 (cfg-active) | 1.000 / 0.953 |
| mini-redis 3d93b42 (28 files) | 1.000 / 1.000 (cfg-active) | 1.000 / 1.000 |

## Limits

- **Items behind every `cfg` gate are kept, with the gate in `metadata.cfg`.** The index does not depend on the
  platform. Two items with one name under different gates are both kept; the second gets a `#line` id suffix.
- **Only test-generating macros are expanded.** Items made by other `macro_rules!`, by proc macros or by
  `include!` of build output are not in the graph.
- **Visibility is not checked.** Code that compiles only names items it can see.
- **Any `.rs` change rebuilds the whole graph,** as for Go.
