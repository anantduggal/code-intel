# 0061. C and C++ are read as files, as written, and graded on what the compiler saw

**Status:** Accepted (C and C++ plug-ins, L1). Extends [0006](0006-calls-traced-below-l3.md): C and C++ symbols are
marked `calls_traced: false` until their calls are traced.

## Context

A C or C++ compiler never sees a source file as written. It sees a translation unit: the file with every `#include`
pasted in, every macro expanded, and one branch of each `#if` kept. An indexer that works like the compiler
(clangd, scip-clang) needs a compile database, the build's flags, and the build's generated headers, and it gives
one configuration's view of the code.

code-intel reads a repository without building it, and the other plug-ins read files one at a time with a
tree-sitter grammar. A tree-sitter grammar does not preprocess. Real C and C++ lean on the preprocessor in ways that
break a parse: export and specifier macros before declarations (`LUA_API`, `LEVELDB_EXPORT`, `FMT_CONSTEXPR`),
namespace macros (`FMT_BEGIN_NAMESPACE`), thread-safety annotations (`GUARDED_BY(mu_)`), `extern "C" {` opened
inside `#ifdef __cplusplus`, and macro calls the grammar cannot read, after which its error recovery can swallow a
thousand lines.

## Decision

- **Files, not translation units.** Each file is parsed once, as written. No compile database is needed, every file
  counts once (a header is not re-read per includer), and a build takes seconds.
- **Every `#if` branch is read.** Each definition keeps the conditions around it in `metadata["cfg"]`, as the Rust
  plug-in keeps `#[cfg]`. Twins in two branches are two nodes. `__cplusplus` is decided per file, because it is
  defined exactly when the file is compiled as C++.
- **A header's language** is the repository's when it has one; in a mixed repository a header is C++ when it has
  C++-only syntax outside its `#ifdef __cplusplus` branches.
- **Macros that break declarations are rewritten in place, byte for byte**, before parsing: specifier macros become
  what they expand to, attribute-only macros and the `extern "C"` idiom become spaces, namespace macros become their
  namespaces, comments inside continued directives become spaces. Only macros the repository defines are touched.
  No offset or line moves, so a node's span and source are the file's.
- **Two repairs from the text, where the tree is wrong.** A token scan gives each definition its namespace when the
  grammar's tree lost it. A function body that runs past the brace that closes it by count ends there, and the
  swallowed stretch is parsed again. Neither applies inside a class body.
- **Graded by the compiler's view.** scip-clang indexes the build's translation units; the oracle
  (`eval/oracle/cfamily_scip.py`) counts symbols a reader would name, only in files the build compiled, and judges
  precision only where the index has an opinion: not in `#if` branches the build did not take.

## Alternatives

- **Translation units through libclang or clangd.** Exact for one configuration, but it needs a compile database and
  a toolchain at build time, a configured and often built tree (generated headers), and minutes per repository. It
  sees one branch of each `#if`, and re-reads each header per includer. Kept as the oracle, not the reader.
- **A real preprocessor pass before parsing** (`cpp -E` per file without the includes). It loses the spans of what
  it expands, drops the branches not taken, and needs the build's `-D` flags to pick them.
- **Parse as written, with no rewrites.** The first runs, measured on the same four repositories: fmt lost its
  `fmt::` namespace on 719 definitions, every `class LEVELDB_EXPORT X` was a function named `X`, three of lua's API
  functions (`LUA_API lua_CFunction lua_atpanic (..)`) were named after their return type, and one unreadable body
  in redis's Lua 5.1 swallowed ten functions.
- **Expand every macro the repository defines.** Most macros are code (`luaV_fastget`, `FMT_FORMAT_AS`), and
  expanding them changes offsets. The rewrites cover the families that break declarations, and leave the rest.

## Evidence

scip-clang 0.4.3 on compile databases for four pinned repositories, 0 translation units in error:

| Repository | Recall | Precision (index has an opinion) | Nodes set apart |
|---|---|---|---|
| lua 5.4.7, C | 1.000 (2248 / 2248) | 0.9996 | 307 in branches not built |
| redis 7.2.17, C (jemalloc not built) | 0.996 (8432 / 8465) | 0.9999 | 988 in branches not built |
| fmt 12.1.0, C++ (library and tests) | 0.992 (5723 / 5771) | 0.9995 | 764 in branches not built; 418 at a definition a macro makes (googletest's `TEST`) or a conversion operator the index names by its own spelling of the type |
| leveldb 1.23, C++ | 0.999 (1127 / 1128) | 1.000 | 70 in `db/c.cc`'s `extern "C" {` block, where the index records no definition |
| leveldb 1.23, C | 1.000 (20 / 20) | 1.000 | 16 in `c.h`'s `extern "C" {` block |

Each rewrite and repair was added for a measured loss and checked by the grade. The specifier rewrite, macro names
read from the `#define` itself, and an include guard that must be a file's first item moved lua's recall from 0.9947
to 1.000. The namespace rewrite and the textual namespaces took fmt from 719 definitions outside `fmt::` to 15 (most
of them `std::` specialisations). The body cut gave back the ten functions after redis's Lua 5.1 `forstat`, and 72
definitions in jemalloc's `ctl.c`.

## Consequences

- C and C++ need no compile database and no toolchain; a header defined in two branches shows both.
- The graph holds every configuration's definitions, so a search can return a Windows-only function on a Linux
  build. `metadata["cfg"]` says which branch it is in.
- Definitions only a macro's expansion creates (`TEST(Suite, Name)` making `Suite_Name_Test`) are one node named by
  the macro's arguments, not the expansion's symbols.
- Includes (L2) and calls (L3) are to follow the same reading: an `#include` resolved against the repository's
  include directories, and calls by name within what each file sees.
