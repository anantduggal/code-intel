Changed

- **Go: calls, types and dead code follow the language's own rules.** Names are resolved scope by scope and types are
  read in full, generics included, so a call links by the type of what it is called on. The types of other modules are read
  too, from `vendor` or Go's download folder, in the versions `go.mod` names; nothing is downloaded.
  - `impact` and `callers` of a type now name the functions, types and files that use it. Before, a type had no users.
  - A call through an interface of the project is a possible call of each method that fits it, wherever the graph links
    the two: in `impact`, `diff-impact`, `callers`, `callees`, `context`, `tests-for`, `trace` and the caller counts, in one
    step and with the interface's method named. Such a caller is listed under "will break" only where one type fits and the
    build knows that no other can, which it does not say of Go code yet.
  - Which declaration a name means is worked out for each build: per platform, processor feature, tag or Go release, and
    for each program where a folder has several. A type counts for an interface only if some build has both.
  - A function used as a value, and the methods of a type handed over as an interface, count as used. Functions, methods
    and types get a dead-code verdict. Generated files are read and marked, and get none.
  - Not linked yet: a call through an interface of Go's own library, unless a type of the project is known to fit it.
    That is so far one that embeds it. The Go page, `docs/go.md`, lists the other limits.
  - A build does more for this: on cli/cli about 2.4 times the work, 14 seconds instead of 6. Generated files were skipped
    before, so a repository full of them takes far longer: envoy's go-control-plane about 50 seconds instead of 2. Any edit of
    a Go file still builds everything again.
