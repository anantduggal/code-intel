# Go support

`code-intel build` indexes Go (`.go`) files by default with the built-in `go` plug-in (tree-sitter-go, MIT). It needs
no Go toolchain. Turn it off with `--no-language go`.

## What is indexed

| Level | Graph content |
|---|---|
| L1 symbols | One File node per `.go` file. Functions, methods, types, type aliases, and the methods an interface declares. The fields of a struct that has a name, the constants and the package variables, each with its type and its value as written. |
| L2 imports | IMPORTS from a file to every file of the module package it imports, or to one ExternalModule node per package of another module. |
| L3 calls | CALLS from each function or method to the module function or method it calls. A call in the value of a package variable comes from the File. |
| L3 values | REFERENCES from whatever names a module function or method without calling it (`RunE: runList`) to that function. REFERENCES also from a place that hands a type over as an interface, see below. |
| L3 fields | READS and WRITES from each function or method to the field that it reads or sets, with every line and what is put in; for a constant or a package variable REFERENCES and WRITES. Code that runs when the package loads counts as the File's. A field of an embedded type is its own type's. A field of another module, or of a struct without a name, is no symbol. |
| L4 types | USES_TYPE from whatever names a type of the module (a parameter, result, field, literal, conversion, assertion or type switch) to that type, with every line where it does (`metadata.places`, where there are several). IMPLEMENTS from a type and its methods to each module interface it satisfies. |
| L4 dead code | Functions, methods and types get a `dead_status`. |

A package in `testdata`, or in a directory that starts with `_` or `.`, is read only when a package that is read
imports it: Go leaves these out of `./...` too. `vendor` holds other modules, which are not part of the graph.

**Generated files are read too.** A file with Go's marker, `// Code generated ... DO NOT EDIT.`, and each symbol in it
carry `metadata.generated`. They never get a dead-code verdict. A repository that is mostly generated code therefore takes
much longer than its own code would: envoy's go-control-plane, with 2,165 of 2,263 files generated, about 50 seconds and
1.6 GiB on a laptop, and 1.8 seconds without them.

## How a call is resolved

A call links when the type of what it is called on is known; there is no guessing by name.

- **Names are looked up block by block,** so a variable that hides another, or a package, or a builtin, is the one meant.
- **Types are read in full:** pointers, slices, maps, channels, functions kept in fields (`opts.Config()`), every
  result of a call, structs without a name, aliases, and package variables from their value.
- **A member is the one at the shallowest depth** through embedded types, as in Go, worked out for each build where the types
  differ.
- **Generics** take their type arguments as written, or read them from the arguments. The standard library's generics
  are known (`slices.Collect`, `sync.OnceValue`, `errors.AsType`), so a type that goes through them comes back.
- **The types of other modules** are read from where Go itself has these modules: the project's `vendor` folder, for the packages
  that its `modules.txt` lists, else Go's download folder (`go env GOMODCACHE`), in the version that `go.mod` names after its
  `replace` lines. So `row, _ := table.Get(key); row.Save()` links to the project's `Save`. Only declarations are read,
  nothing is downloaded, and nothing of these modules enters the graph. A build notes which folders it looked for, so the next
  update sees a module that was downloaded, or edited in `vendor`, since.
- **A variable whose type is not known may hold what is assigned to it:** `row = newRow(); row.Save()` is a possible call of that
  type's method. This is so where a module is not on the machine: `go mod download` gets it.
- **The name of an import** is the one in the package's own clause, whatever its path ends with. Where the package is not on the
  machine, the files that import it say its name: Go refuses an import that a file does not use, so the name stands before a dot
  in each of them. Where that leaves two names possible, neither hides a variable or a function of the project.
- **A call through an interface** links to the interface's method. The methods it may run have an IMPLEMENTS link
  (confidence 0.5) to that method, one from each module type that satisfies the interface, whether the type declares the
  method or embeds it. So the links grow with the calls plus the types, not with the calls times the types.
- **An interface written in place** (`x.(interface{ Close() error }).Close()`) has a symbol for each of its methods, where
  it is written, and the call links to that. Places that ask for the same methods share the IMPLEMENTS links of the first
  one, and link to it. Such a symbol is known by the declaration it stands in and by its turn there
  (`interface#run-1.Close`), as the second `init()` of a file is `init#2`: an edit above it does not make it another one.
- **Which types satisfy an interface** is read from both method sets: the methods a type declares and those of what it
  embeds, the standard library's types included (`struct{ *net.TCPConn }` is a `net.Conn`). Signatures are compared by
  the types they mean, with type arguments. An unexported method belongs to its package. What is not known counts as
  fitting: a type parameter without its argument, the length an array takes from a constant, an alias for another type
  in each build or one of more than 65,536 characters written out, an interface inside a signature that embeds another, and
  any exported method that an embedded type may bring from a module that is not on the machine.
- **An interface of another module** (`w.Write(b)` on an `io.Writer`) has a node for the method, `io.Writer.Write`, of kind
  ExternalModule, when a type of the module embeds the interface and has that method, with its signature
  where the interface is known.
- **`metadata.dispatches`** marks all of these methods and names the one with the IMPLEMENTS links: a call to a marked
  method may run every method without the mark that has an IMPLEMENTS link to the named one.

### What a place depends on without calling it

These places stop compiling when the function or method changes, so each has a certain REFERENCES link to it:

- **A type handed over as an interface** (`return &NotFound{}` as an `error`, `http.Client{Transport: retry}`,
  `var _ Store = &Disk{}`): to the type's methods that the interface asks for. The link to the interface's own is of the kind
  USES_TYPE: the place needs its shape and runs no other type's method. `metadata.via_interface` names the interface, and `metadata.lacks` a type that surely has no such method, a place that Go refuses. An interface of
  the standard library has no symbol: there that link goes to the type, and `metadata.asks_for` names the method. Comparing the two, a map key, `range` into a variable that exists and a
  type argument count as well. The standard library's interfaces are known, and what its functions, types and variables
  ask for.
- **A package variable that takes its type from a function** (`var sleep = pause`): from each user of the variable to
  the function. `metadata.via_variable` names the variable.

### Calls between Go and C

A Go file with `import "C"` is read as cgo reads it (`pipeline/languages/cgo.py`): the comment above the import is a C file in the folder
of the Go file, and `C.name` means what `name` means there. The [rules for C](c-cpp.md) lead from it: a function of the comment itself, one
of a header that it includes, or one of another C or C++ file of the repository.

- `C.price(n)` is a call of `price`, `C.price` without a call is a reference to it, and calls in the comment are calls of C functions.
- C code that calls a Go function with `//export goTotal` above it calls that function.
- What C has from outside the repository (`C.free`, `C.int`) has no link, and neither has a C type. cgo's flags (`#cgo CFLAGS: -I..`) are
  not read: an include finds its header anywhere in the repository.
- An edit of C code, or of a Go file that imports C, updates both languages. After any other edit of Go code C stays as it is.
- C code of other modules in `vendor/`, which Go lists in `vendor/modules.txt`, is left out, as the Go files there are.

### Files for different builds

`open_unix.go` and `open_windows.go` can each declare `open`. A call links to every one of them, marked
`metadata.build_twin`:

- a declaration in the calling file, or the only one that a build of this file can have, is the one meant: a call in
  `net_linux.go` never links to `open_windows.go`. File names, `//go:build` lines, the older `// +build` lines and
  `import "C"` (which needs `cgo`) count alike, and two files that declare one name are never built together;
- the declaration a plain `go build` always compiles is certain; one that only `-tags` or a Go older than the `go` line
  would compile is possible;
- when the machine or the toolchain decides (a platform, a processor feature such as `amd64.v3`, `cgo`, a Go version
  newer than the `go` line in `go.mod`), all are possible and none is certain. The same holds for a method that only one
  of a type's declarations has, and for a name that is a type or a function in one build and an alias or a variable in
  the other;
- fields, results, variables and types are what they are in the builds of the calling file, whichever kind of thing each
  declares: a struct here, an alias or an interface there. Where those differ, a method that they share is certain and
  the others are possible;
- several programs in one folder are kept apart. A file with its own `main` that no build can have beside another one
  (`go run gen.go`, or a folder of small programs) has its own names first and then those of the files without a `main`.
  A file of the package never links to a script's names.

## What an update does

After an edit, `code-intel build --incremental` and a review read again the packages in which a file changed, or in which something means
something else now: the name of a package that it imports, what a dot import brings, for which builds a file is compiled. What the other
packages declare is taken over from the last build, as the `go` command does with its build cache; the same holds for the packages of other
modules. Then all of it is compared name by name with the last build, and calls are followed again in:

- the files that changed;
- a file that says a name which means something else now: its signature, its type, the packages it is looked up in, or a name that it
  is made of, through however many steps. Most edits inside a function body change none of these;
- a file that calls a method which an interface has from another module (`w.Write` of an `http.ResponseWriter`), when the project now has
  a type with that method and had none, or the other way round;
- a file that calls such a method on an interface written in place (`func shut(c interface{ io.Closer; Flush() })`): in every update, for
  it has no name to ask by.

All other links are taken over. Which types fit an interface is worked out anew for the whole project. After a change of `go.mod` or
`go.work`, or of a package of another module that the last build looked for, every Go file is done again.

## How dead code decides

A symbol is alive while something alive calls it, names it as a value, or names it as a type. It starts from:

| Root | `alive_reason` starts with |
|---|---|
| `main` of a command, `init` | `alive_entry` |
| An exported function or type of a package another module can import: not `main`, not below `internal/` | `alive_public_api` |
| A function bound by `//export` or `//go:linkname` | `alive_exported` |
| Everything in a `_test.go` file | `alive_test` |

A type keeps its exported methods alive, because an interface of another module (`fmt.Stringer`) may ask for them.

## Measured

Each call and each type name was compared with what `go/types` says stands at that line and column (Go 1.27.5 on
macOS, one run), in the files that a plain build of the root module compiles there. No fix was made for the first two, so they
show what a project that nobody looked at gets, and they are small. Misses found in the others were fixed.

| Project | Calls into the project | No link | Only possible | Certain and wrong | Type names right |
|---|---:|---:|---:|---:|---:|
| google/btree aeba20f | 475 | 0 | 0 | 0 | 293 of 293 |
| chi v5.2.1 | 1,015 | 0 | 1 | 0 | 316 of 316 |
| ollama v0.40.25 | 64,017 | 8 | 114 | 0 | 39,390 of 39,390 |
| cli/cli v2.108.0 | 33,166 | 0 | 21 | 0 | 24,545 of 24,545 |
| envoy's Go API v1.40.0 | 25,142 | 0 | 0 | 0 | 36,376 of 36,376 |
| cloudflare/circl v1.6.5 | 15,758 | 0 | 803 | 0 | 8,440 of 8,440 |
| golang.org/x/tools v0.54.0 | 15,192 | 0 | 187 | 0 | 9,609 of 9,609 |
| caddy v2.11.9 | 8,835 | 0 | 18 | 0 | 7,525 of 7,525 |
| nebula v1.11.2 | 5,139 | 0 | 11 | 0 | 2,268 of 2,268 |
| gin v1.12.0 | 3,470 | 0 | 0 | 0 | 1,771 of 1,771 |
| bubbletea v2.4.1 | 1,447 | 0 | 4 | 0 | 991 of 991 |
| golang.org/x/sys v0.50.0 | 1,075 | 0 | 270 | 0 | 485 of 485 |

Seven more were compared (gods, cobra, chroma, validator, go-tpm, ugorji/go's codec and OpenTelemetry's metric SDK): no call
without a link, none certain and wrong, and 167 of 63,422 only possible.

"Only possible" are declarations that differ per platform, Go version or tag. Ollama's 8 are calls that cgo generates and
that no source file contains. The other modules were in Go's download folder.

## Limits

- **What a call through an interface may run is listed per method, not per call.** A call of `Close` on an interface that
  embeds `closer` links to `closer.Close`, so it lists each type that is a `closer`. One that is not the larger interface can
  still run there, inside a type that wraps it. A call on `box[int]` lists what fits any `box[T]`, and a call in a Linux file
  lists the Windows types too.
- **A type handed over as an interface of another module, or to a function of one,** has no link to the methods asked for where
  that module is not on the machine.
- **A type that has the methods of another module's interface, but does not embed it,** is not listed as what a call
  through that interface may run.
- **What only a build with `-tags` gives a value** is not followed: `x := open(); x.Close()` links to the method of the
  type that a plain build gives `x`.
- **A method expression on an interface written in place** (`(interface{ Close() }).Close`) has no link: the grammar does
  not read it.
- **An unused exported function of an importable package is not reported,** even in a repository that is only a program.
- **An unused exported method is not reported** while its type is in use.
- **A call through a function value** (`handler(w, r)`) has no CALLS link. The function counts as used where it is named.
- **A method without export of another package counts as the same name** where an embedded type brings one, and an
  interface that is declared differently per system is compared in one build only. Go tells them apart.
- **Any `.go` change rebuilds the whole graph.**
