# Rust support

`code-intel build` indexes Rust (`.rs`) files by default with the built-in `rust` plug-in (tree-sitter-rust, MIT).
`code-intel languages` shows its maturity. Turn it off with `--no-language rust`.

## What is indexed

| Level | Graph content |
|---|---|
| L1 symbols | One File node per `.rs` file. Functions, methods (inherent `Type.m`, trait impls `<Type as Trait>.m`), trait members, structs, unions, enums, traits, type aliases, consts, statics, `macro_rules!` (`name!`), extern fns, and the functions that test-generating macros expand to (`rgtest!(name, ..)` → `fn name`, and one per row of a table macro `cases! { name: input, .. }`). Each has line spans, docs, attributes, `cfg` gates and `is_test`. DEFINES edges run from a type to its methods, even when the `impl` sits in another module. |
| L2 imports | IMPORTS from a file to the file that defines each item it `use`s, with `pub use` re-exports followed to the definition. One ExternalModule node per external crate (`std`, `serde`, ...). |
| L3 calls | CALLS from each function, method, trait default method and const/static initializer to the workspace function, method or macro it calls. Path calls (`f()`, `Type::new()`, `Self::f()`, `<T as Trait>::f()`) are tier `same_file` or `import_resolved`. Method calls (`recv.m()`) are tier `receiver_method` (confidence 0.8), resolved from the receiver's inferred type. Calls inside macro arguments (`assert_eq!(..)`, `format!(..)`) count for the enclosing function. |
| L3 values | REFERENCES from whatever names a function or method without calling it (`app.add((first, second))`, `.map(Shape::area)`) to that function, see below. |
| L4 heritage | IMPLEMENTS from a type to each workspace trait it implements, and from each impl method to the trait's declaration of it (`<StandardSink as Sink>.matched` → `Sink.matched`). EXTENDS from a trait to its workspace supertraits. Impls of std or dependency traits (`Display`, `From`) make no edge, because those traits have no node. |
| L4 dead code | Functions and methods get a `dead_status`, from the roots rustc itself starts from: `main`, trait impl items, a library's public API, `#[no_mangle]`/`extern`, functions an attribute names. Types, consts and macros are not judged yet. |

Qualified names are Rust paths with the crate name: `mini_redis::db::Db::get`, `<Frame as fmt::Display>::fmt`.

**Procedural macros.** The function under `#[proc_macro]`, `#[proc_macro_attribute]` or `#[proc_macro_derive(Show)]` is the macro, by the
name that the attribute gives it. `seven!()`, `#[traced]`, `cfg_attr(.., traced)` and `#[derive(Show)]` have a CALLS link to it with
`metadata.macro`, from the function, the type or the constant they stand in or on; on an `impl` from its type. The name is looked up in the
macros' own namespaces, so a function `seven` or a trait `Show` beside it keeps its own links. What the macro writes is not in the graph.

**Functions handed over.** A function that is named and not called (an argument, a tuple, an array, a field, what a function gives back, a `static`
table, a macro's argument) has a `REFERENCES` link from who names it. `metadata.call_at` is the line and column of its name, and `metadata.places`
holds all of them, in the order of the source, when there are several: `(first, second)` and `(second, first)` differ there. What the order means is
the library's rule. A trait's method (`.map(Shape::area)`) leads to the trait's declaration, and from there to its implementations as a call does; a
function with versions under several `cfg`s to each that can be built with the place. With several `impl From<X> for Error`, `.map_err(Error::from)`
leads to the one for the type that it is given. Where nobody here can say that type it has a possible link (0.6) to each, and `PathBuf::from` one to a
project's own impl for `PathBuf`, since it may be one of std's. What stands in a macro call has a possible link, too (`routes![index]`, `route!(GET
"/" => index)`): the macro alone knows what it makes of the name. In one that takes expressions (`vec![first]`, `$f:expr` in a macro of the project)
it is certain. A name in the body of a `macro_rules!` has no link, nor has the name that a test macro gives its function (`rgtest!(name, ..)`).

**Uses of a type.** A function that builds a struct or an enum of the project (`Twig { .. }`, `Leaf(1)`, `.map(Leaf)`, a unit struct,
a variant), or takes one apart in a pattern, has a `USES_TYPE` link to it. `metadata.source_line` is the first line, `metadata.places` holds
all of them when there are several, and `metadata.built` those that build a value. A type that is only named, as in `fn f(t: &Twig)` or
`schema_for!(Twig)`, has no link. In the body of a
`macro_rules!` the macro is the user, and the name is looked up where the macro is used; where nobody uses it, the link is possible only.

**Uses of a constant.** Who names a `const`, a `static` or an associated constant has a `REFERENCES` link to it, and who sets a `static mut`
(`COUNT = 1`, `ROWS[0] = 1`) a `WRITES` link with `metadata.values`; one that lends it, `&mut COUNT`, possibly sets it. `metadata.call_at` is the
first place, `metadata.places` holds all when there are several. The user is the function, or outside of one the type, the signature or the constant
whose text names it: `struct Buf { all: [u8; LEN] }`, `enum Way { A = LEN as isize }`, `const MAX: usize = LEN`. Uses are read in patterns (`LEN =>
..`, `0..=LEN`), as a const argument (`Of::<LEN>`), in what a macro is given, in the format string of one of std's (`"{LEN}"`, `"{x:LEN$}"`) and in the
body of a `macro_rules!`, where the macro is the user. A name in a pattern is the constant only where one of that name is in scope in a build that has
this code, and never in a `for`, a parameter or a `let` without an `else`; a const parameter, a variable, a type and a constant of a block inside hide
it. A constant that stands in another one's value, in a type or in a macro's words is no symbol. `T::MAX` with `T: Size` is the constant of the trait, and that
of each impl has an `IMPLEMENTS` link to it; so is `<G<u16> as Size>::MAX` where an impl is for some arguments only, `impl Size for G<u8>`, and `<&Buf
as Size>::MAX`.

A link is possible only (0.6) where
- a macro may do anything with the name or the text that it is given, or nobody uses the macro whose body names it;
- one of several impls without a trait is meant, `impl G<u8>` and `impl G<u16>`. `G::<u16>::MAX` is certain, and `G::<Short>::MAX`, by
  another name of the type, is not. Nor is `G::<N>::MAX` with a constant or a parameter, or `G::<u32>::MAX` where a trait has the constant for it;
- two traits of a type have the constant, `S::MAX`: the one in scope is meant;
- a type of another crate may have such a constant itself, `u8::BITS` beside `impl Size for u8`.

The head of an impl (`impl Tr<LEN> for Buf`), an associated type and the bounds of a trait have no user yet, nor has `Self::MAX` in an impl for
`Option<Buf>`, `[Buf; 2]` or a tuple.

**Fields.** Each named, tuple and variant field is a node (`src/lib.rs:Order.paid:Field`, `State.Open.since`, `Pair.0`) that names its type in
`metadata.owner`. A function has a `READS` or `WRITES` link to a field, with its `lines` and, where it sets the field, `values`. Whose field
`x.paid` is, the type of `x` says: where the plug-in cannot tell the type, there is no link. What is put into an entry of a field
(`x.lines[0] = line`) is put into the field. Possible writes are `&mut x.paid`, `ref mut` in a pattern and `*x.count = 1`. A literal that is
given to a macro which may take it for a pattern (`case![Open { since }]`) is a possible read and a possible write. A name that a pattern
gives to a field sets it, too: `Open { since } => *since += 1`. `callers` and `impact` of `Order.paid` answer with who sets and who reads it, and
where the type has a method of that name, with the callers of the method as well. Of a type that stands twice under two `cfg`s each version is
asked that can be built with the place, and `Handle.raw` finds the field in each version that has it. Search and dead code leave fields out.

A file can define one path twice, mostly under two `cfg`s. `callers`, `impact` and `context` of `crate::pick`, `Handle::new` or `src/lib.rs:pick` then
answer with each version under a heading of its own, in JSON under `versions`; `pick#2` or an id asks for one alone. The methods of both versions of
a type are listed at the first one.

## How the crate and module structure is found

- **Crates come from `Cargo.toml`.** That covers workspace members, the lib, bins (`src/main.rs`, `src/bin/*`,
  `[[bin]]`), tests, examples, benches and build scripts. Dependencies are read by package name, with
  `package = "..."` renames and `workspace = true`.
  When only the local package version or a comment changes, an update can reuse the Rust graph.
  It compares the settings used by the Rust reader, including locked dependencies, the Rust version
  pin and the selected Cargo home. For a change in `Cargo.lock`, it checks the packages each call
  looked up, including indirect dependencies and failed lookups. A change to an unrelated package
  can leave the calls in place. Rust source edits in the same update still run as usual.
- **Modules follow `mod` declarations as rustc does:** `x.rs`, `x/mod.rs`, non-mod-rs directories, `#[path]` and
  inline `mod x { }`. Directories are not used. A file that no `mod` reaches still gets a module derived from its
  path, and is marked `orphan`.
- **Paths resolve over that tree:** `crate`, `self`, `super`, items, child modules, `use` bindings, globs, enum
  variants, then the crate's Cargo dependencies and `std`/`core`/`alloc`. Types and values are separate
  namespaces, so `search::run` names the module `search` even next to a `fn search`.
- **Glob imports** follow Rust's [import visibility](https://doc.rust-lang.org/reference/items/use-declarations.html#use-visibility)
  and [module access rules](https://doc.rust-lang.org/reference/visibility-and-privacy.html#vis.access).
  A private import is visible to the module and its descendants. A restricted import such as `pub(super) use`
  widens that scope to the named ancestor and its descendants. Lookup follows a shared route once and
  remembers the answer for this build, including when the name is absent.
- **A `use` inside a function** holds in the block it is written in. A name there means what the innermost block's
  `use` brings in, the named ones before the globs, and only then what the module says. This goes for types too:
  `use model::*; let p: Pt = load(); p.show()` calls `model::Pt::show`, also where the module has a `Pt` of its own.
  A glob does not bring in a type or module that is private to where it comes from.
- **A glob of a module** gives what can be seen from there: with `pub use t::*` in `m`, `m::go` is no private `fn go` of `t` and nothing that `t` brings
  in by a private `use`, for a caller inside `t` either. What a macro writes counts as `pub` where its text is not read, since nobody can say it.
  So does what stands in a file that several `mod` lines bring in, `tests/common/mod.rs`.

## How method calls are resolved

A method call is linked by the receiver's type; a name alone never makes a link. Where nobody here can say the type, since the value comes
from another crate, the traits in scope decide, as in Rust: a call is a possible one (0.6, `metadata.receiver = "unknown"`) of the project's trait
that alone has a method of that name with as many arguments, is implemented for a type of another crate or for a type parameter, and
while no type of the project has such a method of its own.

`impact` on a trait method lists both its callers and the impls a signature change breaks, through the IMPLEMENTS
edges. On ripgrep, `code-intel impact Sink::matched` finds 10 symbols that use it directly: the 9 impls and
`Core.sink_matched`.

- **Types come from the code around the call:** `self`, parameter and `let` types, struct literals, return types
  (through `?`, `.await`, `unwrap`, Option/Result combinators), fields, and `for` / `if let` / `match` / closure
  bindings. References, `Box`/`Rc`/`Arc`, lock guards and `impl Deref` are followed to the inner type.
- **A parameter's pattern is read as a `let`'s,** with the type beside it: `(key, app): (Key, App)`, `Pair { a, .. }: Pair`,
  `State(app): State<App>`. Where `State` is a type of another crate, its field is not known. One with one type argument, taken apart
  into one part, most likely holds that argument, so a call on `app`, and on what comes from it, is possible (0.6), with
  `metadata.receiver = "likely"`.
- **The same holds where it is not taken apart:** with `app: web::Data<App>`, `&State<Arc<App>>` or a static `Lazy<App>`, a call `app.db()`, a field
  `app.paid`, `app.0` and what comes from them are possible (0.6), for the other crate can have a method of that name itself. The number of
  arguments has to fit, a method that takes the value itself, `fn close(self)`, is out unless the type is `Copy` (rustc, E0507), and a trait
  that the project implements for the wrapper comes first. A type of another crate with several type
  arguments is followed where the others are functions, `Lazy<App, fn() -> App>`.
- **An empty container takes its types from what is put in it:** after `let mut v = vec![]` (or `Vec::new()`,
  `BTreeMap::new()`, `HashSet::new()`), the first `v.push(x)`, `insert(..)` or `entry(k)` gives the element, key and
  value types, as rust-analyzer infers them, so `v.iter()` and closures over the elements resolve further down.
  A type written on the `let` is never replaced.
- **Awaiting a value** uses the output of its resolved standard `IntoFuture` or `Future` implementation.
  Awaiting an async function once yields its declared return type, even when that type can itself be awaited.
  For an async block the tail expression supplies the output. Pinning or boxing a future preserves it.
- **Collection element types** flow from the iterator into placeholders in `collect::<Vec<_>>()` and
  `collect::<Result<Vec<_>, _>>()`. The latter collects the success values. A type on the
  receiving `let` works too, including `anyhow::Result<Vec<_>>` and `indexmap::IndexSet<_>`.
- **A block's value is its last expression, read with the block's own `let`s:** so a closure such as
  `|| { let mut c = dir.command(); c.set(); c }`, or `let made = { let c = make(); c };`, gives `c`'s type to what
  calls it or reads it.
- **Type names** resolve through the module and its imports before the prelude. A local type
  or alias called `String` keeps its own methods. The full path `std::string::String` still names the standard type.
- **Generic and trait-object receivers** (`T: Trait`, `impl Trait`, `dyn Trait`) link to the trait's declaration of
  the method, with `metadata.dispatch = "trait"`, as rust-analyzer does. Such a call may run each impl, so `callers`,
  `impact` and `trace` of an impl's method show it as possible, in one step, also when only one impl is known: a macro,
  an impl for a type parameter or another crate can add one. `metadata.dispatches` and `dispatches_open` mark the
  trait's method.
- **What a method of a generic type gives** is read with the arguments of the type that has the method, at the end of the way through
  pointers and `Deref`: `Arc<Registry<User>>`'s `first()` gives a `User`.
- **Function items** can receive methods from blanket implementations constrained by a callable
  trait and from traits that extend those implementations. The receiver must resolve to a function
  and the argument count must match. A unique visible candidate stays possible (0.5) because
  other bounds and the return type may still rule it out.
- **Of several methods with one name** a call leads to the one that Rust runs (Rust Reference, method-call expressions): the value's type, then a reference to
  it, then a mutable one, then the same behind each `*`; at each of these the type's own method before a trait's. Of traits those in scope count, also by a glob
  or `as _`; of impls those whose arguments fit: `impl Cache<u8>` is not for a `Cache<u16>`; of one trait in several impls, `impl Put<u8>` and `impl Put<u16>`,
  the one that takes what is given, or gives what a `let` asks for. Where the code does not say how a value is borrowed, or for which argument, each method
  that it can be is a possible call (0.6), with their number in `metadata.one_of`.
- **A type that a macro writes** (`seek!(pub enum Seek { .. })`) has no node. Its methods belong to the `Seek` of the module where its own `impl Seek` stands,
  so a value of that type leads to them, also where several files have a `Seek` each.
- **What is for a reference or a pointer** (`impl Mark for &Boxed`, `impl Mark for Box<Boxed>`) is not the type's own: a path, `Boxed::mark(&b)`, does not
  lead to the first, and a call on a box asks the second before it looks at what is in it. Whose an impl with arguments is, `impl Mark for Cache<u8>`,
  the values of a struct can say, `Cache(1u8)`; where nobody here can, each method that it can be is a possible call.
- **An impl for a type parameter** (`impl<T: Named> Tag for T`, for `&T` too) gives its methods to each type that meets the bounds, after the type's
  own methods and those of the traits written for it. The trait must be in scope. A bound of the workspace is met by an impl of the project, one
  such impl may lead to the next (four steps); one of std or of another crate by the project's own impl or derive. Of a type of another crate
  nobody here can say it: then the call is possible (0.6), and has no link where it is a type of std, which may have a method of that name.
- **A type of another crate has methods itself**, and Rust takes these before a trait's: with `impl Creator for Arc<T>` in the project, `Arc::new(1)`
  runs std's `new` and has no link, `Creator::new(1)` and `<Arc<_> as Creator>::new(1)` run the project's. A method that takes the value comes before
  one of std that takes a reference to it, as in Rust. For std's types the list `pipeline/languages/rust_std_methods.txt` says what they have, for which
  arguments (`HashMap::new` is for the hasher of std alone, `Cell::get` for what is `Copy`) and since which version, which counts where
  `rust-toolchain` or `rust-version` names an older one; `tools/rust_std_methods.py` writes it from the documentation of a toolchain. For another crate
  its source says it, in the version that `Cargo.lock` names for this package and with the features that the package asks for: from `vendor/` or from
  cargo's folder on this machine (`CARGO_HOME`). It is read and never run. Where it is not there, or a macro or a derive can have written more, the
  call is a possible one (0.6), with `metadata.receiver = "unread"`.
  When an update reuses a call from an unchanged file, it keeps track of the installed folders that call depends on.
  An update or a review checks the source selected in the current Cargo home. Switching between two homes that
  supply the same crate keeps the graph. Removing it or finishing a partial installation can change the link even with no source edit.
  A version that Cargo has marked complete is treated as immutable. Manual edits inside its cache are outside this check.
  A review of code that has no `Cargo.lock` in git reads the one in your folder. It can be of another branch, so it counts only where it has all
  that the `Cargo.toml` files under review ask for:
  each member of the workspace and each package that one needs by a `path`, in the version that it has now, a version of each dependency, and each
  crate that a feature needs. Where it lacks one, or is in a format that `cargo` does not read, it says nothing until `cargo` has written it again.
  Nor does one that has a crate from elsewhere than crates.io, such as a fork by `git`, or beside a `[patch]` of one of its crates, or where cargo has no source
  here of a crate that a package names and each build needs. It answers only for the packages that are surely built with it. One that is a link counts for nothing.
- **Several impls of one generic trait** (`impl From<u32> for T`, `impl From<String> for T`): the impl whose trait
  argument matches the argument's type.
- **A call to an item with cfg twins** links every twin that can be built with the call, marked `metadata.cfg_twin` where there are several. A `cfg` on
  the function counts, and so does one on the statement, arm, field or element that the call stands in.
- **So does a call by a name that a `use`, a glob or a `mod` gives to two things, each under a `cfg`** (`#[cfg(unix)] use unix::open;` beside
  `#[cfg(windows)] use windows::open;`), and what is called on the types behind such a name. A path that names one of the two leads to that one alone.
  What stands under `cfg(test)` is what the tests of its crate get, and nobody else. What can never be built together with the caller is left out: a function under
  `cfg(feature = "ai")` does not call what stands under `cfg(not(feature = "ai"))`.

For a macro invoked in a module, trait or impl, `callers` names the file once per macro,
however many times the file invokes it. A generated function with its own node owns its
invocation instead.

**Items in a macro call.** Where the words between the brackets of such a call are items and nothing else (`cfg_fs! { pub mod fs; }`,
`pin_project! { pub struct Take<T> { .. } }`, `lazy_static! { static ref TABLE: T = make(); }`), they are read like any other item, at their own
place, also in a call in a call; so is each branch of `if #[cfg(X)] { .. } else { .. }`, the form of `cfg_if!`, under its `cfg`. No macro is known
by its name. Where the project itself writes the macro, the `cfg` that it puts in front of each item counts, and one that writes nothing of what it gets
stays closed. A function that a macro gets and nobody uses is suspected at most, never told dead: the macro may make a test of it, or
hand it out. A call that holds anything else (`bitflags!`, a table of cases) stays as it is.

An unqualified macro from a dependency needs an import, including a matching `#[macro_use]`.
Rust keeps imports and exports inside `cfg_attr` across build configurations.

## How dead code decides

A Rust function is alive when an alive function calls it, or when it is a root
([decision 0060](decisions/0060-plugin-dead-code-roots.md)). The reason is in `metadata.alive_reason`:

| Root | `alive_reason` starts with |
|---|---|
| `fn main` of a binary, example, build script, test or bench crate | `alive_entry` |
| Any item of an `impl Trait for Type` block (`fmt`, `drop`, `from`, `next`: std and operators call them) | `alive_protocol` |
| A trait's declaration of a method that an impl implements | `alive_protocol` |
| A library crate's public API: `pub` and reachable from the crate root through `pub mod` or `pub use`, or a `pub` type that an exposed signature or field names | `alive_public_api` |
| `#[no_mangle]`, `#[export_name]`, a declaration in an `extern` block | `alive_exported` |
| A function that an attribute macro hands out of the crate, on the function, its `impl` or a `mod` around it: `#[pyfunction]`, `#[pymethods]`, `#[napi]`, `#[wasm_bindgen]`, `#[tauri::command]`, `#[uniffi::export]`, `#[cxx::bridge]`, `#[program]`, `#[Object]`, `#[interface]`, `#[OpenApi]`, `#[ctor]` and more | `alive_exported` |
| A function an attribute names (`#[arg(value_parser = parse_millis)]`, `#[serde(default = "port")]`) | `alive_reference` |
| `serialize` and `deserialize` of the module or type that `#[serde(with = "path")]` names on a field or a variant, each where the type derives its trait | `alive_reference` |

Some uses are not calls: a function named wherever an expression may stand (`.map(Error::regex)`, `0 => stop`,
`done as *const ()`) or in the tokens of a macro call, and a call written in a `macro_rules!` body. These keep a
function alive only while the function using it is alive. They are in `metadata.dead_code_refs` of the user, and are not
CALLS edges; the first two are REFERENCES edges as well.

**Macro calls outside of any function.** `fuzz_target!(|data: &[u8]| { parse(data); });`, `criterion_group!(benches, sort)` or `proptest! { .. }` is
read as one in a function is, with its file as the user. What only such calls in test code use (`mod tests { proptest! { .. } }`) is reachable
through tests only: it is in `metadata.used_by_tests` of the file. A local in a macro's words, `run!(let parse = 1; ..)`, hides the function of its name,
and a `use` in them, `run!(use crate::deep::parse; parse(1))`, holds in the block that it stands in.

**Attribute macros.** A macro is known by the crate it comes from (the `use` lines, a glob import, `#[macro_use] extern crate`, a renamed
dependency), and what it hands out by its own source: `#[napi] impl` only the methods marked `#[napi]`, `#[wasm_bindgen] impl` only the `pub` ones.
Macros such as `#[tracing::instrument]` leave the function to the crate, so it is judged as without them. What any other macro does with its
function is not known: where nothing uses the function, it is `suspected` with `dead_detail: given_to_macro`, not dead, and what it calls is
kept. The tables are in `pipeline/languages/rust_macros.py`.

**Calls without a link.** `unsafe { node.as_ref().unlink() }` has no link where the type of `node` is not known. A method that such a call may mean
is `suspected` with `dead_detail: unplaced_call`, not dead, and the reason names the place of the call. A call may mean a method with its name and with
as many arguments. Where the type is known and has no such method, only a trait's method is meant: `vec.len()` says nothing about the `len` of a
struct of the project. The rules are in `pipeline/languages/rust_unplaced.py`.

What such a call by a dot is made on is in `metadata.made_on` of the file, as far as it is known: name, type, lines. When a method goes from `Cart`,
`review` leaves out the calls of its name that were made before and are made now on the same type, where `Cart` is not that type, is not behind its
`Deref` and, for a method of a trait, is not among its arguments. It names the call where the type is not known: a type parameter (`T: ToString`), a type of
another crate, what a macro makes, what has another type under another `cfg`. And it names `rc.clone()` on an `Rc<Cart>` when `Cart` loses its `Clone`, though
that compiles: which conditions a type of the standard library puts on its arguments is not read. `diff-impact` has no graph of the time before and names all
of them as unclear.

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
  platform. Items with one name under different gates keep separate IDs, numbered `#2`, `#3` and so on in file order.
- **Macro expansion is partial.** For a local `macro_rules!` in textual scope, the index reads a single
  generated function or method signature from positional `ident` and `ty` arguments. It also handles a
  rule that adds attributes and calls the same macro. Test generators and table macros have separate
  support. Arbitrary expansions, procedural macros and `include!` of build output remain outside the graph.
- **Visibility is not checked.** Code that compiles only names items it can see.
- **Dead code judges functions and methods only.** Structs, enums, consts, statics and macros keep
  `dead_code_roots: false` and get no verdict. Struct literals and const reads have no CALLS edges.
  Neither do functions in a file outside every module tree (`orphan`), which `include!` or a build script may
  still compile.
- **Test helpers are never called dead.** Like every test symbol, a helper in a `#[cfg(test)]` module is alive. On
  ripgrep these are 4 of the 8 functions rustc calls dead.
- **No edge without a type.** A receiver typed only by its later use (`v.sort_by(|a, b| a.name()..)` on an
  un-annotated `Vec`), or by a proc macro's output, makes no edge. Calls into `std` and external crates make no
  edge either, because those crates have no nodes.
- **Any `.rs` change rebuilds the whole graph,** as for Go.
