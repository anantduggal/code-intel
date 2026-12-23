Fixed

- **What a released Go type loses is told.** The review told a removed function or type of a released Go package, but nothing
  when a method, a field, an interface, an alias, a constant or a variable went. It now compares what the package and each of
  its types offer before and after the change. A method that moved to another file, or that an embedded type still brings, is no
  break; one that an embedded type loses is one break that names each public type that had it from there. A name that goes on one
  system only is told with that system. A file with a syntax error, or an embedded type whose module is not on this machine, is
  named where it leaves the answer open. A folder
  that gets a go.mod of its own takes its packages out of the module that released them: told, unless that module asks for the new one.
