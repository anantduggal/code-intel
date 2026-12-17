# C and C++ support

`code-intel build` indexes C and C++ by default with two built-in plug-ins: `c` (tree-sitter-c, MIT) for `.c` and
C headers, and `cpp` (tree-sitter-cpp, MIT) for `.cc .cpp .cxx .c++ .hh .hpp .hxx .h++ .ipp .tpp .inl` and C++
headers. `code-intel languages` shows their maturity. Turn either off with `--no-language c` or `--no-language cpp`.

## What is indexed

| Level | Graph content |
|---|---|
| L1 symbols | One File node per source file and header. Functions; C++ methods, constructors, destructors, operators and conversion operators, in the class body or out of line (`void DBImpl::Get()` is a method of `DBImpl`, with its DEFINES edge from the class); pure virtual methods (`abstract`); classes, structs, unions and enums (scoped enums marked); typedefs and `using` aliases; variables at file or namespace scope and `static` data members (`Constant`, marked `variable`, `const`, `static`); macros (`NAME!`, function-like ones as `Function` with their parameters); test cases a macro defines (`TEST(Suite, Name) { }` → `Suite.Name`, marked `macro_made`). Each has line spans, the comment above it as its docstring, `access` for class members, `template` for templates, `cfg` for the `#if` branches around it, and `is_test`. |
| L2 imports | Each `#include` with a literal path, in every `#if` branch, as an IMPORTS edge from the including file: to the repository file it lands on, or to one ExternalModule per header from outside the repository (`<external>:stdio.h`). The edge keeps the path as written, its line, and `angle` for `<...>`. |

Names: C symbols are their plain names; a struct, union or enum tag's node id says which (`struct line`). C++
symbols are qualified (`leveldb::DBImpl::Get`); an inline namespace adds no segment, and an anonymous one adds none
either. `typedef struct X {..} X;` is one symbol, the struct, marked `typedef`.

Not indexed yet: calls (L3), and the uses dead code needs. C and C++ symbols are marked
`calls_traced: false`, so `code-intel dead` and the communities skip them rather than call them all unused.

## How a file is read

Each file is read as it is written, not as a compiler's translation unit: no headers are pulled in and no macros are
expanded. That makes every file count once, every `#if` branch visible, and a build needs no compile database. What
it costs, and what is done about it:

- **Every branch of `#if` / `#ifdef` / `#else` is read**, and its condition is kept on each definition in
  `metadata["cfg"]` (`["defined(_WIN32)"]`, `["!(defined(_WIN32))"]`). The same name defined in two branches gets
  two nodes; the second id carries its line (`sep#81`). A header's include guard is not a condition.
  `__cplusplus` is known per file: a C header's `#ifdef __cplusplus` branch is never compiled as C, so it is
  skipped, and its `#else` branch always is.
- **A `.h` file's language**: C in a repository without C++ sources, C++ in one without C sources. In a mixed one, a
  header is C++ when it has C++-only syntax outside its `#ifdef __cplusplus` branches.
- **Macros that make the grammar misread a declaration are rewritten in place**, byte for byte, so every span is
  still the span in the file. Only macros the repository itself `#define`s are touched:
  - a specifier macro (`LUA_API` is `extern`, `FMT_CONSTEXPR` is `constexpr`, `LEVELDB_EXPORT` is an attribute)
    becomes what it expands to, as far as it fits. Before a return type the grammar cannot tell it from a type, and
    `LUA_API lua_CFunction lua_atpanic(..)` would be a function named `lua_CFunction`;
  - a function-like macro that expands to an attribute only (`GUARDED_BY(mu_)`, `EXCLUSIVE_LOCKS_REQUIRED(..)`)
    becomes spaces;
  - a namespace macro alone on its line (`FMT_BEGIN_NAMESPACE`) becomes the `namespace fmt{` it opens, and its END
    twin the `}`;
  - the `extern "C" {` a C header opens for C++ inside `#ifdef __cplusplus`, and the `}` that closes it, become
    spaces: the grammar cannot pair that brace;
  - a comment inside a `#define` continued over several lines becomes spaces: the grammar ends the directive at it.
- **Namespaces the grammar loses are found again from the text.** A macro the grammar cannot expand can end a
  namespace early in its tree; a token scan of the file (comments, strings and preprocessor lines skipped) says
  which namespace each definition sits in.
- **A function body that runs past its own brace is cut there.** A body the grammar cannot read
  (`f(MACRO("=") " or ")`) can swallow the definitions after it, sometimes a thousand lines. When the brace that
  closes the body by count comes first, the function ends there and the rest is read again.

## How an include is resolved

A build's include paths live in its build system, which code-intel does not run, so an include is looked up the way
most builds set them up:

1. A quoted include (`"sds.h"`) first looks beside the including file, as every compiler does.
2. A C standard or POSIX header (`<stdint.h>`, `<sys/types.h>`) is the platform's. A repository file of that name is
   a shim for another platform or a test helper, such as jemalloc's `msvc_compat/C99/stdint.h`.
3. Otherwise the include lands on the repository file whose path ends with what is written (`"leveldb/db.h"` is
   `include/leveldb/db.h`). Among several, the nearest to the includer wins. An angle include takes a file outside
   its includer's directory first, because the compiler does not look there for `<...>`: redis-cli.c's `<sds.h>` is
   hiredis's.
4. An include that matches no repository file is external. So is `#include MACRO`, which has no literal path.

## What to expect


Measured against scip-clang 0.4.3 (Apache-2.0), which indexes each translation unit
of a compile database as the compiler sees it. The oracle counts only what a reader of the code would call a symbol:
not fields, enum constants, include guards, unnamed types, anything inside a function body, `using a::B;`
declarations, or the definitions a macro makes out of sight (`TEST(Suite, Name)` defines `Suite_Name_Test` and its
methods at that line). Only the files the build compiled count. Precision leaves out the nodes the index has no
opinion on: those in `#if` branches the build did not take, and the definitions inside a C++ file's `extern "C" {`
block, for which scip-clang 0.4.3 records nothing.

| Repository | Definitions recall | Precision |
|---|---|---|
| lua 5.4.7 (C, 34 translation units) | 1.000 (2248 / 2248) | 0.9996 |
| redis 7.2.17 (C, 143 translation units, bundled dependencies but jemalloc) | 0.996 (8432 / 8465) | 0.9999 |
| fmt 12.1.0 (C++, library and tests, 25 translation units) | 0.992 (5723 / 5771) | 0.9995 |
| leveldb 1.23 (C++, 39 translation units) | 0.999 (1127 / 1128) | 1.000 |
| leveldb 1.23 (its C API header and test) | 1.000 (20 / 20) | 1.000 |

Imports, graded against clang's own record of each include directive in each file it entered
(`eval/oracle/clang_includes.py`). Precision counts only the files and branches the build compiled, because every `#if`
branch is read: the edges from the branches it skipped are extra by design.

| Repository | Imports recall | Precision on the branches built |
|---|---|---|
| lua 5.4.7 | 1.000 (450 / 450) | 1.000 |
| redis 7.2.17 | 0.997 (1217 / 1221) | 0.998 |
| fmt 12.1.0 | 1.000 (372 / 372) | 1.000 |
| leveldb 1.23 (C++) | 1.000 (463 / 463) | 1.000 |
| leveldb 1.23 (C API) | 1.000 (6 / 6) | 1.000 |

redis's misses are an include through a macro (`#include RAX_MALLOC_INCLUDE`) and three targets the graph has no file
for: `commands.def`, and a `release.h` the build generates.

The symbol misses are code the grammar cannot read even after the rewrites: top-level macro calls such as
`BIT_OP(bit_band, &=)` that take the definitions after them, and a few template corners in googletest's headers.

To score a build of your own: write a compile database (`cmake -DCMAKE_EXPORT_COMPILE_COMMANDS=ON`, or
`bear -- make`), index it with `scip-clang --compdb-path compile_commands.json`, build the graph, then run
`python -m eval.oracle.cfamily_scip --index index.scip --repo <repo> --graph <graph dir> --language c` (or `cpp`).

Imports: `python -m eval.oracle.clang_includes collect --compdb compile_commands.json --repo <repo> --out truth.json`
records what clang opens for each include (clang 17 or later, Apple clang 15 or later). Then
`python -m eval.oracle.clang_includes score --truth truth.json --graph <graph dir> --language c` (or `cpp`).
