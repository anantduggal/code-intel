Fixed

- **A changed field is no longer a change of the whole class.** When only a field of a class, struct, interface or enum
  changed, `diff-impact`, the pull request report, the MCP tool and the explorer said that every caller of every method of
  it will break. They now name the field and what became of it, who sets it and who reads it by the links of the graph (Python
  and Go), and the other places in the code that name it, given as unproven. None of these is in a tier.
  - Who uses the class itself is likely affected. Who builds a Python class whose constructor is made from its fields (a
    dataclass, a `NamedTuple`) will break when the new constructor refuses the old call. The same goes for the classes
    below it, whose constructor Python makes from those fields too, and for one that Python no longer lets be defined.
    Python itself decides, on an empty copy of the classes; no code of the repository runs.
  - A change of the header, of a base or of any other code in the class counts as before, and so does a changed method.
  - Python, TypeScript, JavaScript, Go and Rust. A changed comment beside a Go or Rust field is no change of code any more.
