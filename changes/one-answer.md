Changed

- **Your agent asks once who uses a function, and has it all.** The tool `callers` gives every direct user with its lines of code; the limit of 50 is
  gone. In the same call it searches the project's files for the name, as they are at that moment, so no text search is needed after it:
  - A line of code that names it and that no link explains stands in the answer, with its code.
  - What is not it is counted: lines with another symbol of the same name, and where that one is; other definitions. A line in a comment or in a
    settings file is named by file and line, since it can be a use.
  - What has no room is named by file and line.
  - Asked for a constructor, it names who makes one, of its class or of one that inherits it, each with its lines. It named the class, without a line.
  - The rules that `code-intel setup` writes name one call for this question. They named three, and a text search after them. Run `code-intel setup` again
    to get the new ones.
  - A name of several symbols has all of them in one answer, each under its own heading; `path:name` means the one in that file.
  - A method is only looked for as a member (`x.set`): lines with the bare word are counted, not listed.
  - `impact` gives its whole list in the first answer, as far as an answer holds it, and marks what is only possible, through an interface. It
    showed 15 symbols and named a second call.
  - Each row of `impact` beyond the first step says whom it uses on the way, with the line, and the answer says when it holds all that the graph has.
  - Who only needs the shape of a method, since it takes a value as an interface (Go) or implements one, stands apart from who runs it. `code-intel
    impact` in the terminal follows the same rule.
  - `impact` says of a depth that was asked for that only farther users are left out. It said "Lower bound", which read as if it were about all.
  - `code-intel callers` prints every line of a caller, not the first ten.
  - `code-intel sites` searches files over 2 MB and the files of submodules, too.
