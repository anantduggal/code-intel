# C and C++ support

`code-intel build` indexes C and C++ by default with two built-in plug-ins: `c` (tree-sitter-c, MIT) for `.c` and
C headers, and `cpp` (tree-sitter-cpp, MIT) for `.cc .cpp .cxx .c++ .hh .hpp .hxx .h++ .ipp .tpp .inl` and C++
headers. `code-intel languages` shows their maturity. Turn either off with `--no-language c` or `--no-language cpp`.

## What is indexed

| Level | Graph content |
|---|---|
| L1 symbols | One File node per source file and header. Functions; C++ methods, constructors, destructors, operators and conversion operators, in the class body or out of line (`void DBImpl::Get()` is a method of `DBImpl`, with its DEFINES edge from the class); pure virtual methods (`abstract`); classes, structs, unions and enums (scoped enums marked); typedefs and `using` aliases; variables at file or namespace scope and `static` data members (`Constant`, marked `variable`, `const`, `static`); macros (`NAME!`, function-like ones as `Function` with their parameters); test cases a macro defines (`TEST(Suite, Name) { }` → `Suite.Name`, marked `macro_made`). Each has line spans, the comment above it as its docstring, `access` for class members, `template` for templates, `cfg` for the `#if` branches around it, and `is_test`. |
| L2 imports | Each `#include` with a literal path, in every `#if` branch, as an IMPORTS edge from the including file: to the repository file it lands on, or to one ExternalModule per header from outside the repository (`<external>:stdio.h`). The edge keeps the path as written, its line, and `angle` for `<...>`. |
| L3 calls | Each call in a function body, as a CALLS edge to the function, method or macro it reaches, at the line of the call (`call_line`). A macro invocation is a call of the macro, and the functions its body calls are calls of the invoking function too, marked `via_macro`. C++ adds methods through a receiver's declared type, constructors (`T x(..)`, `new T(..)`, `: Base(..)`), and overloads. |
| L4 heritage (C++) | EXTENDS from each class to the classes it derives from (looked up from its scopes and through aliases), and IMPLEMENTS from each method to the base-class method it overrides: the same name in the nearest base that has it, virtual there or above (`virtual`, `= 0`) or declared `override`/`final`. A non-virtual method of the same name only hides the base's and gets no edge. Destructors pair with destructors. A call through a receiver or `this` also reaches every override of its target: CALLS edges at the `override_dispatch` tier (confidence 0.6, marked `dispatch_of`); `Base::f()` never dispatches. |
| L4 dead code | `code-intel dead` judges each C function, and each C++ function and method, that a default build compiles, from the roots a linker keeps (`dead_code_root`) and the uses that are not calls (`dead_code_refs`): see [How dead code is decided](#how-dead-code-is-decided). |

Names: C symbols are their plain names; a struct, union or enum tag's node id says which (`struct line`). C++
symbols are qualified (`leveldb::DBImpl::Get`); an inline namespace adds no segment, and an anonymous one adds none
either. `typedef struct X {..} X;` is one symbol, the struct, marked `typedef`.

Dead code does not judge macros, types and globals: a macro use, a type's use and a global's read are not CALLS
edges. Nor does it judge what C++ calls where no name is written (constructors, destructors, operators) or
instantiates where it is used (templates).

## How a file is read

Each file is read as it is written, not as a compiler's translation unit: no headers are pulled in and no macros are
expanded. That makes every file count once, every `#if` branch visible, and a build needs no compile database. What
it costs, and what is done about it:

- **Every branch of `#if` / `#ifdef` / `#else` is read**, and its condition is kept on each definition in
  `metadata["cfg"]` (`["defined(_WIN32)"]`, `["!(defined(_WIN32))"]`). The same name defined in two branches gets
  two nodes. The second ID carries its position among those definitions (`sep#2`). A header's include guard is not a condition.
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
  closes the body by count comes first, the function ends there and the rest is read again. The calls written in
  that rest belong to the functions read there (lua 5.1's lparser.c: forstat's body ran over the ten functions after
  it, and their calls were forstat's). In C++, where a call is resolved in its caller's scope, they are left out.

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
4. An include that matches no repository file is external.
5. `#include NAME` lands where NAME's path does when the repository defines NAME once, as a path, under no condition
   but its own `#ifndef NAME`: redis's rax.c defines `RAX_MALLOC_INCLUDE` as `"rax_malloc.h"` that way, and a build
   that passes no `-D` includes it. Any other `#include NAME` has no path.

## How a C call is resolved

C has one namespace for functions and macros, and a call names its callee, so a call resolves by name, as the
preprocessor and then the linker would from the calling file. What the file sees comes first: the file itself and
every header it includes, directly or through other headers (the L2 edges). A source file that another one includes,
and whose functions are all `static`, is compiled only inside that file, so it also sees what its includer sees:
redis's `ae.c` includes `ae_epoll.c`, whose `panic()` is the macro of `redisassert.h`, which `ae.c` includes. An
amalgamation's parts (lua's `onelua.c` includes every source file) define functions other files link to, so they are
compiled on their own too and keep their own view. This is read for C only: an included C++ file (fmt's `os.cc`,
which `fmt.cc` and a test include) has methods and functions other files link to, and keeps its own view.

1. **A macro the file sees.** The preprocessor replaces the name before the compiler sees it, so a macro wins over a
   function of the same name: in a file including hiredis's `sdscompat.h` (`#define sdsfree hi_sdsfree`),
   `sdsfree(s)` calls `hi_sdsfree`. A macro in a header the file does not include is never called.
2. **A function the file sees**: its own (a `static` one is visible nowhere else), or a `static inline` one in a
   header it includes.
3. **Of several definitions the file sees**, one name in two `#if` branches, the one a default build compiles, read
   from the branches' conditions: a GCC-compatible, little-endian, C17, non-Windows host, no `-D` option passed. A
   name the repository defines only in headers the file does not include is not defined
   (lua's `LUAI_ASSERT`, from its test build's `ltests.h`). A condition may read the repository's own macros: a
   name's value is that of its one definition the build compiles, followed through other macros (lua's
   `#if LUA_FLOAT_TYPE == LUA_FLOAT_DOUBLE`, where `LUA_FLOAT_TYPE` is `LUA_FLOAT_DEFAULT`, which is 2), and
   `defined(NAME)` holds when one of its definitions surely compiles. A condition does not see the definitions in the
   block it opens (lua.c's `#if !defined(lua_readline)` guards lua_readline's own `#define`s). A name defined only
   under a build option is unknown, not undefined: `make linux` passes `-DLUA_USE_LINUX`, which defines
   `LUA_USE_POSIX`. When it depends on the platform (`__APPLE__`, `__linux__`), the call gets no edge.
4. **Else the linker's choice** among other files' non-`static` functions: the only one of that name; of several,
   the one whose file includes a header declaring it that the caller includes too, since a file implements the
   prototypes it includes (redis's server `debug.c` and its command-line tools' `redisassert.c` both define
   `_serverAssert`, and only `debug.c` includes `server.h`); else the one in the caller's directory. Otherwise there
   is no edge: two programs of one repository may each define the name, and a guess would link the wrong one.

A macro's expansion runs in the calling function, so the calls its body makes are the caller's calls too, resolved
from the calling file and marked `via_macro`. Macros invoked inside the body are followed but get no edge from the
caller: they are the body's own calls (`luaC_barrierback(L, p, v)` calls `luaC_barrierback_` through
`luaC_objbarrierback`). A call through a pointer (`L->f(x)`, `(*fp)(x)`) or to a function outside the repository
gets no edge.

## How a C++ call is resolved

A C++ name is looked up from where it is written, by the qualified names the graph holds (`leveldb::DBImpl::Get`):

1. **A macro the file sees**, as in C. Its body is read as C++ where it is expanded, so `GTEST_LOG_(..)`, which
   expands to `GTestLog(..).GetStream()`, calls the constructor and the method on the temporary.
2. **`f(x)` and `A::f(x)`**: a member of the calling method's class, or of a class it derives from; else the
   innermost enclosing namespace that has the name (`Free` written in `kv::DB::Get` is `kv::DB::Free`, else
   `kv::Free`, else `::Free`). A class's name called (`Slice(x)`) constructs a temporary: its constructor.
3. **`x.f()` and `x->f()`**: a member of `x`'s declared type, read from a parameter, a local (`auto x = new T` is a
   T), a field of the calling class or its bases, `this`, or a call's result (`impl()->Run()` by `Impl* impl()`, or
   a trailing `auto Instance() -> Registry*`). A smart pointer (`std::unique_ptr<T>`) is its T, and an alias
   (`using string_view = basic_string_view<char>;`) is the class it names. A virtual call reaches the method of the
   declared type, which is the one the compiler names. A receiver of unknown type is linked only when one class alone
   has a method of that name; one declared with a type from outside the repository (`std::string s`) is not.
4. **Constructions**: `T x(..)`, `new T(..)`, and a constructor's initializer `: Base(..)` call T's constructor.
   `T x(a)` with a bare name for an argument reads to the grammar as a function declaration (C++'s most vexing
   parse); in a body, it is a construction.
5. **Overloads** (one qualified name defined several times): those taking as many arguments, then the one whose
   parameter types match what is known of the arguments (a literal's type, a declared type, a cast's) and whose
   parameter names match the arguments'. A parameter typed by a template parameter matches anything. Copy and move
   constructors come last.

Operators, implicit conversions, calls through a function pointer, and calls whose receiver is typed by a template
parameter (`ctx.out()` in `template <typename Context>`) get no edge, unless one class alone has the method.

## How dead code is decided

A C program keeps what its linker keeps. Built with each function in a section of its own and linked with
`--gc-sections`, the linker starts from the program's entry and the symbols it must export, and keeps whatever they
reference, by call or by address; the rest is removed. Dead code follows it ([decision 0060](decisions/0060-plugin-dead-code-roots.md)).

The roots, each with its reason in `dead_code_root`:

- **entries**: `main`, and the functions something outside the program calls by name (`WinMain`, `DllMain`,
  `LLVMFuzzerTestOneInput`); a function an attribute hands to the C runtime (`__attribute__((constructor))`, or a
  macro that writes it, as jemalloc's `JEMALLOC_ATTR(constructor)`);
- **a library's API**, read three ways:
  - a prototype written with an export macro, one that expands to `extern`, `dllexport` or default visibility
    (lua's `LUA_API`, `LUALIB_API`). A macro that hides the function (`LUAI_FUNC`, `visibility("internal")` on
    ELF) does the opposite;
  - a header a build file installs: `$(INSTALL) hiredis.h async.h ...` in a Makefile, `install(FILES ...)` in CMake
    or meson, with the file's variables expanded (lua's `$(TO_INC)`);
  - every function of a shared object (`-shared`, `add_library(x SHARED|MODULE ..)`) built in a folder with no
    `main`: redis's example modules export `RedisModule_OnLoad`, which the server looks up by name;
  a non-`static` function with none of these is not API: a program exports nothing;
- **names at file scope**: a function named in a global's initializer (lua's `luaL_Reg` tables), in a macro used at
  file scope, or in a non-C file a source file includes (redis's command table, `#include "commands.def"`).

The uses that are not calls are recorded on the function that makes them (`dead_code_refs`), so a dead function
keeps nothing alive:

- a function used as a value: `signal(SIGINT, handler)`, `{"assert", luaB_assert}` in a local table;
- the names a macro's body writes where the macro is used, pasted ones included: `REGISTER_API(Alloc)` in redis's
  `module.c` expands to `RM_Alloc`;
- each definition a call may reach when C's rules leave the choice to the build: one name in two `#if` branches (lua's
  POSIX `setsignal` and the `#define setsignal signal` of the other branch), or in several files (`ae.c` includes
  `ae_epoll.c` or `ae_select.c` by platform). A CALLS edge says "calls this", so these are not CALLS edges;
- `#define PrintFunction luaU_print` before `void PrintFunction(..)` defines `luaU_print`: its callers reach it.

A function under an `#if` that a default build may not take (lmathlib's 32-bit fallback, loadlib's Windows branch) is
not judged: some other build compiles it, and nothing here can tell which.

C++ adds to these roots:

- **a virtual method**: its class's vtable holds it, and the vtable is kept with any constructor. An override
  implements its base's method (IMPLEMENTS), which dead code keeps alive by itself;
- **a library's API**: a public or protected method of a class written with an export macro (`class LEVELDB_EXPORT
  DB`) or defined in a public header, and a function a public header names. A public header is one a build installs,
  or one under an `include/` folder outside its `internal`, `detail` and `impl` folders. Headers are read as text
  whatever language parses them, so a C++ library's C API counts: leveldb's `include/leveldb/c.h` names the
  functions `db/c.cc` defines. An out-of-line method's access is read from its class body.

A C++ use is any name a body writes: an identifier, a member's name (`x->Flush()`), or a type's name, since the
grammar reads `std::thread t(PosixEnv::BackgroundThreadEntryPoint, this)` as a declaration whose parameter has that
type. The method a call on a receiver reaches cannot always be told (`auto`, a smart pointer, a template's argument),
so a name keeps every function and method it may stand for. That costs recall where names repeat (`Get`, `size`),
never precision.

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
| redis 7.2.17 | 0.998 (1218 / 1221) | 0.998 |
| fmt 12.1.0 | 1.000 (372 / 372) | 1.000 |
| leveldb 1.23 (C++) | 1.000 (463 / 463) | 1.000 |
| leveldb 1.23 (C API) | 1.000 (6 / 6) | 1.000 |

redis's misses are three targets the graph has no file for: `commands.def`, and a `release.h` the build generates.

Calls, graded against the same scip-clang indexes: a call is a reference to a function, method or macro followed
by `(`, inside a function's body, and the caller is that function. Pairs of (caller, callee) are counted once.

| Repository | Calls recall | Precision | Function calls alone: recall, precision |
|---|---|---|---|
| lua 5.4.7 | 0.993 (5581 / 5623) | 0.986 | 0.990, 0.997 |
| redis 7.2.17 | 0.969 (21226 / 21899) | 0.994 | 0.969, 0.996 |
| leveldb 1.23 (C++) | 0.955 (1747 / 1830) | 0.989 | |
| fmt 12.1.0 (C++, library and tests) | 0.701 (3523 / 5026) | 0.784; 0.909 outside templates | |

fmt is mostly templates. scip-clang indexes no reference inside an uninstantiated template, because the types there
depend on the template's arguments. So calls the plug-in reads in template code can be right and still count as
extra. Outside templates and members of class templates, precision is 0.909. Its misses are mostly overloads that
differ only in template-typed parameters (fmt's `detail::write` has dozens), receivers typed by a template parameter,
and annotation macros the index counts as calls (`GTEST_LOCK_EXCLUDED_(mu)` after a method's parameters).

C++ heritage, graded against the inheritance scip-clang records (implementation relationships). The index relates a
class to every ancestor, so the graph's direct EXTENDS edges are closed transitively first.

| Repository | Class to base (EXTENDS): recall, precision | Override to overridden (IMPLEMENTS): recall, precision |
|---|---|---|
| leveldb 1.23 | 0.941 (32 / 34), 1.000 | 0.950 (191 / 201), 0.995 |
| fmt 12.1.0 | 0.924 (159 / 172), 0.988 | 0.902 (83 / 92), 0.424; 1.000 outside class templates |

fmt's extra overrides are all members of class templates (gmock's matcher implementations), which the index does not
instantiate.

The `override_dispatch` CALLS edges are left out of the calls score above, which grades what a call names. They are
graded on their own against the index's calls composed with its overrides (a call of `M` may reach every method
overriding `M`): leveldb 0.957 recall (906 / 947), 0.978 precision; fmt 0.746 (91 / 122), 0.580.

What is left. In lua (42 pairs), 29 are functions passed by value as a macro's argument (`luaH_get` to
`luaV_fastget`, the C functions given to `lua_pushcfunction`). The index records a reference made inside a macro's
expansion at the macro's name, and the `(` after that name reads as a call. The other 13 include calls whose
definition a build option chooses: lua.c's `setsignal` and ldo.c's `LUAI_THROW` and `LUAI_TRY`, under
`defined(LUA_USE_POSIX)`. In redis
(673 pairs), 352 are the by-value effect: `module.c` registers its API by address through `REGISTER_API(name)`,
which pastes `RM_ ## name`. The rest are mostly macros whose definition depends on the platform (`atomicIncr` and its
family, `redis_fsync`, `zmalloc_size`: 89) and `_serverAssert` calls (57) made through macros the default build does
not settle. The index was built on macOS, so its `zmalloc_size` is the `__APPLE__` one; on Linux it is glibc's.

The symbol misses are code the grammar cannot read even after the rewrites: top-level macro calls such as
`BIT_OP(bit_band, &=)` that take the definitions after them, and a few template corners in googletest's headers.

Dead code, graded against gcc's linker (`eval/linker_dead_code.py`): each repository's programs are compiled with
each function in a section of its own and linked with `--gc-sections` from their true roots only (each `main`, lua's
API from its installed headers, leveldb's exported symbols). A function is dead when every link holding it removed it.

| Repository, programs linked | Functions graded | Linker removes | Flagged dead | Precision | Recall |
|---|---|---|---|---|---|
| lua 5.4.7, `lua` | 1,073 | 0 | 0 | none to judge | none to judge |
| redis 7.2.17, `redis-server` (vendored `deps/` not graded) | 3,878 | 139 | 67 | 0.970 (65 / 67) | 0.468 (65 / 139) |
| leveldb 1.23, `libleveldb.so` and `leveldbutil` | 497 | 6 | 3 | 0 / 3 | 0 / 6 |

56 functions of 7 dead shapes planted in each repository are all flagged, and the linker removes each of them.
redis's misses are kept alive by a caller: mostly code the grading build does not compile (redis's in-file tests under
`#ifdef REDIS_TEST`, the jemalloc-only defrag code), since a call in any `#if` branch is a use. leveldb's 3 flags are
inline functions in internal headers that nothing in the repository calls, which both links keep anyway.

To score a build of your own: write a compile database (`cmake -DCMAKE_EXPORT_COMPILE_COMMANDS=ON`, or
`bear -- make`), index it with `scip-clang --compdb-path compile_commands.json`, build the graph, then run
`python -m eval.oracle.cfamily_scip --index index.scip --repo <repo> --graph <graph dir> --language c` (or `cpp`).
Its report has `definitions` and `calls`; `--detail out.json` lists the missed and extra ones.

Imports: `python -m eval.oracle.clang_includes collect --compdb compile_commands.json --repo <repo> --out truth.json`
records what clang opens for each include (clang 17 or later, Apple clang 15 or later). Then
`python -m eval.oracle.clang_includes score --truth truth.json --graph <graph dir> --language c` (or `cpp`).

Dead code: build the programs on Linux as `eval/linker_dead_code.py` describes, then
`python -m eval.linker_dead_code score --functions <repo>-functions.jsonl --graph <graph dir> --language c` (or
`cpp`; `--skip-dir deps` leaves a vendored folder ungraded). `python -m eval.linker_dead_code plant` plants dead code in
a copy.
