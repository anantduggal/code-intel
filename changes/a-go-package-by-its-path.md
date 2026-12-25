Fixed

- **Go: a type of another module is no longer taken for one of the standard library.** `log.Logger` of `github.com/go-kit/log` was read as Go's own
  `log.Logger`, a struct, wherever the source of that module is not on the machine, and a review said "no longer match its signature" of calls that
  hand over `nil`. A package of another module is known by its import path now, and a folder `log` of the project is not mixed up with Go's `log`
  either: a caller that hands over the wrong one of the two is told. Where a module is not on the machine, another path proves no other type, since
  the one can be an alias of the other: a change from `github.com/go-kit/kit/log` to `github.com/go-kit/log` breaks no promise of a release.
