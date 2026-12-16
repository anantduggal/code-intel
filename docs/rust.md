# Rust support

`code-intel build` indexes Rust (`.rs`) files by default with the built-in `rust` plug-in (tree-sitter-rust, MIT).
`code-intel languages` shows its maturity. Turn it off with `--no-language rust`.

## What is indexed

| Level | Graph content |
|---|---|
| L1 symbols | One File node per `.rs` file. Functions, methods (inherent `Type.m`, trait impls `<Type as Trait>.m`), trait members, structs, unions, enums, traits, type aliases, consts, statics, `macro_rules!` (`name!`), extern fns, and the functions that test-generating macros expand to (`rgtest!(name, ..)` → `fn name`, and one per row of a table macro `cases! { name: input, .. }`). Each has line spans, docs, attributes, `cfg` gates and `is_test`. DEFINES edges run from a type to its methods, even when the `impl` sits in another module. |
| L2 imports | IMPORTS from a file to the file that defines each item it `use`s, with `pub use` re-exports followed to the definition. One ExternalModule node per external crate (`std`, `serde`, ...). |
| L3 calls | CALLS from each function, method, trait default method and const/static initializer to the workspace function, method or macro it calls. Path calls (`f()`, `Type::new()`, `Self::f()`, `<T as Trait>::f()`) are tier `same_file` or `import_resolved`. Method calls (`recv.m()`) are tier `receiver_method` (confidence 0.8), resolved from the receiver's inferred type. Calls inside macro arguments (`assert_eq!(..)`, `format!(..)`) count for the enclosing function. |
| Heritage (L4, part) | IMPLEMENTS from a type to each workspace trait it implements, and from each impl method to the trait's declaration of it (`<StandardSink as Sink>.matched` → `Sink.matched`). EXTENDS from a trait to its workspace supertraits. Impls of std or dependency traits (`Display`, `From`) make no edge, because those traits have no node. |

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

## How method calls are resolved

A method call links only when the receiver's type is known; there is no guessing by name.

`impact` on a trait method lists both its callers and the impls a signature change breaks, through the IMPLEMENTS
edges. On ripgrep, `code-intel impact Sink::matched` finds 10 symbols that will break: the 9 impls and
`Core.sink_matched`.

- **Types come from the code around the call:** `self`, parameter and `let` types, struct literals, return types
  (through `?`, `.await`, `unwrap`, Option/Result combinators), fields, and `for` / `if let` / `match` / closure
  bindings. References, `Box`/`Rc`/`Arc`, lock guards and `impl Deref` are followed to the inner type.
- **Generic and trait-object receivers** (`T: Trait`, `impl Trait`, `dyn Trait`) link to the trait's declaration of
  the method, with `metadata.dispatch = "trait"`, as rust-analyzer does. Ask `impact` on the trait method to reach
  those callers.
- **Several impls of one generic trait** (`impl From<u32> for T`, `impl From<String> for T`): the impl whose trait
  argument matches the argument's type.
- **A call to an item with cfg twins** links every twin, marked `metadata.cfg_twin`.

## What to expect

Measured against rust-analyzer's SCIP index, built with full cargo metadata. Run
`python -m eval.scip_oracle --index <scip> --repo <repo> --graph <graph dir>`.

| Repository | Definitions recall / precision | Imports recall / precision | Calls recall / precision |
|---|---|---|---|
| ripgrep 15.2.0 (100 files, 53k lines) | 0.9995 / 0.9995 (cfg-active) | 1.000 / 0.953 | 0.9996 / 0.997 |
| mini-redis 3d93b42 (28 files) | 1.000 / 1.000 (cfg-active) | 1.000 / 1.000 | 1.000 / 1.000 |
| fd 10.2.0 (24 files; oracle without dependencies) | 1.000 / 0.993 (cfg-active) | 1.000 / 1.000 | 1.000 / 0.987 |

IMPLEMENTS edges against rust-analyzer's impl symbols (`impl#[StandardSink][Sink]matched().`): ripgrep 1.000 / 1.000
(982 edges: 122 type → trait, 860 method → declaration). mini-redis and fd implement no workspace traits.

Most remaining call extras are calls inside a function behind an off feature (`cfg(feature = "pcre2")`), which a
rust-analyzer index of the default features does not see. The calls phase takes about 0.4 s on ripgrep.

## Limits

- **Items behind every `cfg` gate are kept, with the gate in `metadata.cfg`.** The index does not depend on the
  platform. Two items with one name under different gates are both kept; the second gets a `#line` id suffix.
- **Only test-generating macros are expanded.** Items made by other `macro_rules!`, by proc macros or by
  `include!` of build output are not in the graph.
- **Visibility is not checked.** Code that compiles only names items it can see.
- **Dead code skips Rust symbols for now.** Trait impl methods, `main`, a library's public API and `#[no_mangle]`
  functions are live without a caller in the graph, and dead code does not model those Rust roots yet. Reporting
  them would call most Rust functions dead, so they are left out until L4
  ([decision 0012](decisions/0012-dead-code-roots-before-dead-code.md)). `callers` still shows when a function has
  no callers.
- **No edge without a type.** A receiver typed only by its later use (`v.sort_by(|a, b| a.name()..)` on an
  un-annotated `Vec`), or by a proc macro's output, makes no edge. Calls into `std` and external crates make no
  edge either, because those crates have no nodes.
- **Any `.rs` change rebuilds the whole graph,** as for Go.
